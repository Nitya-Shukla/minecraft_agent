import collections
import logging
import threading
import time
from dataclasses import dataclass, field

from mc_agent import config

log = logging.getLogger("mc_agent.reflex")

TRIGGER_PRIORITY = ["drowning", "falling", "low_hp_combat", "hostile_nearby", "hunger"]

# velocity_y below this (blocks/tick, negative = downward) counts as falling.
# Normal walking produces small negative jitter; a real fall accelerates past
# -0.5 within ~3 ticks. Jumping up (positive velocity) is never falling.
FALLING_VELOCITY_THRESHOLD = -0.5
# distance_to_ground_below is null when nothing solid exists within the leaf's
# 8-block scan: that is WORSE than any measured distance, not safer, so it
# maps to this sentinel (comfortably > the 3-block trigger threshold).
GROUND_UNKNOWN_DISTANCE = 99.0
# Hostiles closer than this trip the hostile_nearby trigger (spec section 4).
HOSTILE_TRIGGER_RADIUS = 4.0

# Vanilla Minecraft maxima, used as the "nothing is wrong" defaults when a
# world_state dict is missing the corresponding field entirely.
MAX_AIR = 20
MAX_HEALTH = 20
MAX_FOOD = 20


@dataclass
class ReflexEvent:
    trigger: str
    action_taken: str
    position: dict
    threat_position: dict | None = None
    timestamp: float = field(default_factory=time.time)
    # Whatever the mitigating leaf primitive actually returned, e.g. move_to's
    # honest {"arrived": false, "position": {...}} when no path existed. Stays
    # None when the leaf call raised, since there is no result in that case.
    # Without this, a mitigation that silently did nothing is indistinguishable
    # from one that worked, and move_to's honesty fix reaches no consumer.
    action_result: dict | None = None
    # False when this firing landed inside the retrigger cooldown: the danger
    # was still mitigated (abort + leaf action ran), but it was NOT handed to
    # the observer as a note -- one continuous danger counts once in the
    # event log, while the mitigation itself runs on every tick the
    # condition holds.
    counted: bool = True


# Conditions and actions for each trigger, keyed by name. TRIGGER_PRIORITY (above)
# is the actual mechanism that determines which trigger wins when several are
# true at once: check() below iterates TRIGGER_PRIORITY in order and returns the
# first match, so reordering TRIGGER_PRIORITY changes real behavior rather than
# just a comment.
#
# Every read below is a .get() with a "danger absent" default rather than a
# direct ws[...] index: the derived fields (fall_distance, hp_drop_this_tick,
# nearby_hostiles_within_4) are produced by enrich_world_state() below, and a
# raw/partial payload that skipped enrichment must degrade to "no trigger",
# never to a KeyError crash inside the safety layer.
_CONDITIONS = {
    "drowning": lambda ws: ws.get("air", MAX_AIR) < 5,
    "falling": lambda ws: ws.get("fall_distance", 0) > 3,
    "low_hp_combat": lambda ws: ws.get("hp_drop_this_tick", 0) > 4 or ws.get("health", MAX_HEALTH) < 6,
    "hostile_nearby": lambda ws: ws.get("nearby_hostiles_within_4", False),
    "hunger": lambda ws: ws.get("food", MAX_FOOD) < 6,
}

# "low_hp_combat" covers two spec rows: "HP drop >4 in one tick -> flee" and
# "HP < 6 -> eat if available, else flee". The table below holds the flee
# response for the sudden-drop case; check() swaps in "eat_or_flee" when the
# trigger fired on low absolute HP alone (no big drop this tick), and act()
# resolves that to a real eat -- falling back to the flee -- at mitigation time.
#
# DELIBERATE DEVIATION from spec section 4 (documented like the LoS and 20->10
# Hz ones): "flee toward last-safe-position" has no last-safe-position tracker
# yet. The flee target is computed instead as directly-away-from-the-threat
# when a threat position is known, else a vertical retreat (_flee_target
# below). That always moves the bot OUT of the immediate danger, which is the
# load-bearing half; remembering a known-good position to run TO is a later
# refinement.
_ACTIONS = {
    "drowning": "surface",
    "falling": "place_block_underneath",
    "low_hp_combat": "flee_to_last_safe_position",
    "hostile_nearby": "retreat_or_wall",
    "hunger": "eat",
}


class Reflex:
    def __init__(self, leaf_client):
        self._leaf = leaf_client

    # check() consumes the ENRICHED world-state shape: the raw leaf payload
    # (which now carries `air`, `is_on_ground`, `velocity_y`,
    # `distance_to_ground_below` and `nearby_hostiles`) passed through
    # enrich_world_state() below, which derives `fall_distance`,
    # `hp_drop_this_tick` (by diffing successive ticks -- the leaf holds no
    # cross-call state by design), `nearby_hostiles_within_4` and
    # `threat_position`. ReflexRunner does that mapping every tick. The
    # defensive .get() defaults remain so a raw/partial payload degrades to
    # "no trigger" instead of a KeyError crash in the safety layer.
    #
    # DELIBERATE DEVIATION from spec section 4: the spec's hostile trigger is
    # "hostile mob within 4 blocks + LoS", but the pinned mineflayer (4.x) has
    # no reliable entity line-of-sight API (bot.canSeeBlock() is blocks-only),
    # so the leaf ships no LoS field rather than a fake one. LoS is treated as
    # unknown-and-assumed-true: the trigger fires on distance alone. That errs
    # toward firing behind a wall (a wasted retreat) rather than not firing in
    # the open (a death).
    def check(self, world_state: dict) -> ReflexEvent | None:
        # `position` is the one field real data always carries, but if it is
        # somehow absent perception is broken outright: return None rather than
        # inventing coordinates, since every mitigation action below is computed
        # relative to the bot's position and a fabricated one would send the bot
        # somewhere arbitrary.
        pos = world_state.get("position")
        if pos is None:
            return None
        threat_position = world_state.get("threat_position")

        for trigger in TRIGGER_PRIORITY:
            if _CONDITIONS[trigger](world_state):
                action = _ACTIONS[trigger]
                if trigger == "low_hp_combat" and world_state.get("hp_drop_this_tick", 0) <= 4:
                    # Fired on low absolute HP alone (spec: "HP < 6 -> eat if
                    # available, else flee"), not on a sudden drop. Under
                    # active attack (drop >4) stopping to chew is wrong, so
                    # eat-first applies only to this quiet case.
                    action = "eat_or_flee"
                return ReflexEvent(trigger, action, pos, threat_position)

        return None

    def tick(self, world_state: dict) -> ReflexEvent | None:
        event = self.check(world_state)
        if event is None:
            return None
        return self.act(event)

    def act(self, event: ReflexEvent) -> ReflexEvent:
        """Execute the mitigating leaf primitive for an already-detected
        trigger. Split from tick() so ReflexRunner can insert the `abort`
        preemption call between detection and mitigation."""
        pos = event.position
        flee_target = self._flee_target(pos, event.threat_position)

        if event.action_taken == "eat_or_flee":
            # Spec section 4: "HP < 6 -> eat if available, else flee". Try the
            # eat first; the leaf's honest {"ate": bool} return decides. Any
            # failure (no food, leaf error) degrades to the flee, never to
            # doing nothing.
            try:
                result = self._leaf.call("eat", {})
            except Exception:
                result = None
            if isinstance(result, dict) and result.get("ate"):
                event.action_taken = "eat"
                event.action_result = result
                return event
            event.action_taken = "flee_to_last_safe_position"
        # place_block_underneath calls the `place` primitive without an explicit
        # item — place() (Task 5) already handles "not holding the target item"
        # by returning placed:false rather than raising, so this degrades safely
        # rather than crashing; item-aware fall-catching is a later refinement.
        action_to_call = {
            "surface": ("move_to", {"x": pos["x"], "y": pos["y"] + 3, "z": pos["z"]}),
            "place_block_underneath": ("place", {"x": pos["x"], "y": pos["y"] - 1, "z": pos["z"], "item": None}),
            "flee_to_last_safe_position": ("move_to", flee_target),
            "retreat_or_wall": ("move_to", flee_target),
            "eat": ("eat", {}),
        }
        method, params = action_to_call[event.action_taken]
        try:
            result = self._leaf.call(method, params)
            # Capture, don't discard: the leaf's return value is the only place
            # the truth about whether the mitigation worked exists (e.g.
            # move_to's {"arrived": false} when pathfinder found no path). A
            # consumer -- the ReflexEventLog, a live loop, a test --
            # needs it to tell "fled successfully" from "tried to flee and
            # didn't move".
            event.action_result = result if isinstance(result, dict) else None
        except Exception:
            # The danger was real and correctly detected even if the
            # mitigating leaf call failed (e.g. pathfinder timing out on
            # complex terrain). A failed mitigation must never crash the
            # caller — and the caller still needs to know the trigger fired,
            # since a mitigation that keeps failing while the bot stays in
            # danger is arguably more important to count, not less.
            pass
        return event

    @staticmethod
    def _flee_target(pos: dict, threat_position: dict | None, distance: float = 5.0) -> dict:
        """Pick a move_to target that actually moves the bot away from danger.

        If a threat position is known, move `distance` blocks away from it along
        the (bot - threat) direction, normalized per-axis so the move is not a
        no-op even when the threat is exactly aligned on one axis. If no threat
        position is available (real nearby-hostile position data isn't wired up
        yet), fall back to a vertical retreat consistent with the "surface"
        action — never a same-position no-op.
        """
        if threat_position is None:
            return {"x": pos["x"], "y": pos["y"] + 3, "z": pos["z"]}

        dx = pos["x"] - threat_position["x"]
        dz = pos["z"] - threat_position["z"]
        magnitude = (dx**2 + dz**2) ** 0.5

        if magnitude == 0:
            # Threat is directly on top of the bot horizontally; pick an
            # arbitrary escape axis rather than dividing by zero.
            dx, dz, magnitude = 1.0, 0.0, 1.0

        return {
            "x": pos["x"] + (dx / magnitude) * distance,
            "y": pos["y"],
            "z": pos["z"] + (dz / magnitude) * distance,
        }


# ---------------------------------------------------------------------------
# Perception adapter: raw leaf payload -> the trigger-table fields
# ---------------------------------------------------------------------------

def enrich_world_state(raw: dict, previous_health: float | None) -> dict:
    """Derive the fields the trigger table reads from the raw leaf payload.

    The leaf reports only raw physical facts (spec section 2: no decisions in
    the leaf); everything judgment-shaped happens here:

      hp_drop_this_tick       previous tick's health minus this tick's (>= 0).
                              The leaf holds no cross-call state by design, so
                              the diff across successive ticks is ours to make.
      nearby_hostiles_within_4  any hostile closer than HOSTILE_TRIGGER_RADIUS.
                              LoS is unavailable (see the comment in check())
                              so distance alone decides.
      threat_position         nearest hostile's position (the leaf sorts
                              nearest-first) -- gives _flee_target a real
                              direction to flee AWAY from.
      fall_distance           0 unless genuinely falling (airborne with
                              velocity_y below FALLING_VELOCITY_THRESHOLD);
                              then the measured empty space below, or
                              GROUND_UNKNOWN_DISTANCE when the leaf found
                              nothing solid within its 8-block scan (null =
                              worse than any measured distance, not safer).
    """
    ws = dict(raw)

    health = raw.get("health")
    if previous_health is not None and isinstance(health, (int, float)):
        ws["hp_drop_this_tick"] = max(0, previous_health - health)
    else:
        ws["hp_drop_this_tick"] = 0

    hostiles = raw.get("nearby_hostiles") or []
    ws["nearby_hostiles_within_4"] = any(
        isinstance(h, dict) and h.get("distance", GROUND_UNKNOWN_DISTANCE) < HOSTILE_TRIGGER_RADIUS
        for h in hostiles
    )
    if hostiles and isinstance(hostiles[0], dict) and hostiles[0].get("position"):
        ws["threat_position"] = hostiles[0]["position"]

    on_ground = raw.get("is_on_ground", True)
    velocity_y = raw.get("velocity_y", 0)
    if not on_ground and isinstance(velocity_y, (int, float)) \
            and velocity_y < FALLING_VELOCITY_THRESHOLD:
        below = raw.get("distance_to_ground_below")
        ws["fall_distance"] = below if isinstance(below, (int, float)) else GROUND_UNKNOWN_DISTANCE
    else:
        ws["fall_distance"] = 0

    return ws


# ---------------------------------------------------------------------------
# The runner: the thread that makes Reflex an actual safety layer
# ---------------------------------------------------------------------------

class ReflexRunner:
    """Ticks Reflex continuously on its own daemon thread (spec section 4).

    Per tick: read world state from the leaf (short timeout -- a stale answer
    is useless to a safety layer, skip and read fresh next tick), enrich it,
    check the trigger table, and on a firing: call `abort` (preemption -- any
    in-flight actuator call, e.g. a move_to Hermes issued over MCP, resolves
    with aborted:true), take the mitigation, then hand the note to the
    observer (the ReflexEventLog that get_status reports from) via
    observe_reflex(). Calls no LLM and touches no memory directly.

    NEVER STOPPABLE: deliberately no stop()/close() method -- the spec is
    explicit that nothing, including the `stop` MCP tool, halts Reflex. The
    thread is a daemon, so it dies only with the process.
    _shutdown_for_tests() exists solely so the test suite doesn't leak
    spinning threads; production code must never call it.

    Retrigger cooldown: after a firing, the same trigger is not COUNTED (no
    observer note) for `retrigger_cooldown` seconds so one continuous danger
    reads as one firing in the event log, not one entry per tick. The
    mitigation itself is NEVER suppressed: abort + the mitigating primitive
    run on every tick the condition holds. A *different* trigger firing is
    never suppressed in any way.
    """

    def __init__(self, leaf_client, observer=None, reflex: Reflex | None = None,
                 tick_hz: float | None = None,
                 retrigger_cooldown: float | None = None):
        self._leaf = leaf_client
        self._observer = observer
        self._reflex = reflex or Reflex(leaf_client)
        hz = tick_hz if tick_hz is not None else config.REFLEX_TICK_HZ
        self._interval = 1.0 / hz
        self._cooldown = (retrigger_cooldown if retrigger_cooldown is not None
                          else config.REFLEX_RETRIGGER_COOLDOWN)
        self._previous_health: float | None = None
        self._last_fired: dict[str, float] = {}
        self._thread: threading.Thread | None = None
        self._test_shutdown = threading.Event()

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True, name="reflex")
        self._thread.start()

    def is_alive(self) -> bool:
        """Whether the safety loop is currently ticking.

        Deliberately read-only: there is no counterpart that stops it (spec
        section 4 -- reflex is never stoppable, including via the stop tool),
        so this exists to let callers assert the loop survived something, not
        to manage its lifecycle.
        """
        return self._thread is not None and self._thread.is_alive()

    def _run(self) -> None:
        while not self._test_shutdown.is_set():
            started = time.monotonic()
            try:
                self.tick_once()
            except Exception:  # noqa: BLE001 -- the safety loop must never die
                log.exception("reflex tick crashed; continuing")
            elapsed = time.monotonic() - started
            remaining = self._interval - elapsed
            if remaining > 0:
                self._test_shutdown.wait(remaining)

    def tick_once(self) -> ReflexEvent | None:
        """One full detect -> preempt -> mitigate -> note cycle. Public so
        tests (and the chaos suite) can drive single deterministic ticks."""
        try:
            raw = self._leaf.call("get_world_state", {},
                                  timeout=config.REFLEX_STATE_TIMEOUT)
        except Exception:  # noqa: BLE001 -- leaf down != reflex down
            return None
        if not isinstance(raw, dict):
            return None

        world_state = enrich_world_state(raw, self._previous_health)
        health = raw.get("health")
        if isinstance(health, (int, float)):
            self._previous_health = health

        event = self._reflex.check(world_state)
        if event is None:
            return None

        # The cooldown gates ONLY the count and the observer note, never the
        # mitigation (safety-critical): a danger that persists or recurs
        # inside the window -- e.g. Hermes walking the bot back toward the
        # creeper 3s after the first flee -- must still be aborted and
        # mitigated on every tick the condition holds. Returning early here
        # used to leave the safety layer deliberately silent while a 1.5s
        # creeper fuse burned down.
        now = time.monotonic()
        last = self._last_fired.get(event.trigger)
        event.counted = not (last is not None and self._cooldown > 0
                             and (now - last) < self._cooldown)
        if event.counted:
            self._last_fired[event.trigger] = now

        # Preempt FIRST: the abort makes any in-flight actuator primitive
        # (issued by Hermes over MCP) resolve promptly (aborted:true) so the
        # mitigation isn't fighting a still-running pathfinder goal.
        try:
            self._leaf.call("abort", {}, timeout=config.REFLEX_STATE_TIMEOUT)
        except Exception:  # noqa: BLE001 -- still mitigate even if abort failed
            log.warning("reflex abort call failed", exc_info=True)

        self._reflex.act(event)

        if event.counted and self._observer is not None:
            try:
                self._observer.observe_reflex(event)
            except Exception:  # noqa: BLE001 -- bookkeeping must not stop mitigation
                log.exception("observer bookkeeping raised on reflex note")
        return event

    def _shutdown_for_tests(self) -> None:
        """TEST-ONLY teardown so the suite doesn't leak spinning threads.
        Production reflex is never stopped -- see the class docstring."""
        self._test_shutdown.set()
        if self._thread is not None:
            self._thread.join(timeout=5)


# ---------------------------------------------------------------------------
# The observer: a bounded record of what the safety layer did
# ---------------------------------------------------------------------------

def event_to_note(event: ReflexEvent) -> dict:
    """A ReflexEvent as a JSON-serializable note for the MCP get_status tool."""
    return {
        "trigger": event.trigger,
        "action_taken": event.action_taken,
        "position": event.position,
        "threat_position": event.threat_position,
        "action_result": event.action_result,
        "timestamp": event.timestamp,
    }


class ReflexEventLog:
    """Thread-safe, bounded log of counted reflex firings.

    This replaces the Director as the consumer of reflex notes: the runner
    calls observe_reflex() on every counted firing (see the retrigger-cooldown
    rules on ReflexRunner), and the MCP get_status tool reads recent() back
    out so Hermes can see what the safety layer did while it wasn't looking.
    Appends happen on the reflex thread; reads on the MCP thread.
    """

    def __init__(self, maxlen: int = 50):
        self._events: collections.deque = collections.deque(maxlen=maxlen)
        self._lock = threading.Lock()

    def observe_reflex(self, event: ReflexEvent) -> None:
        with self._lock:
            self._events.append(event)

    def recent(self, n: int = 5) -> list[dict]:
        """The last `n` counted firings, oldest first, as JSON-ready notes."""
        with self._lock:
            events = list(self._events)
        return [event_to_note(e) for e in events[-n:]] if n > 0 else []
