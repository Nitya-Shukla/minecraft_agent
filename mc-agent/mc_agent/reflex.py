import time
from dataclasses import dataclass, field

TRIGGER_PRIORITY = ["drowning", "falling", "low_hp_combat", "hostile_nearby", "hunger"]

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


# Conditions and actions for each trigger, keyed by name. TRIGGER_PRIORITY (above)
# is the actual mechanism that determines which trigger wins when several are
# true at once: check() below iterates TRIGGER_PRIORITY in order and returns the
# first match, so reordering TRIGGER_PRIORITY changes real behavior rather than
# just a comment.
#
# Every read below is a .get() with a "danger absent" default rather than a
# direct ws[...] index. See the big comment above check() for why: most of these
# fields are not produced by anything in the codebase yet, so a direct index
# would raise KeyError the moment real perception data is passed in.
_CONDITIONS = {
    "drowning": lambda ws: ws.get("air", MAX_AIR) < 5,
    "falling": lambda ws: ws.get("fall_distance", 0) > 3,
    "low_hp_combat": lambda ws: ws.get("hp_drop_this_tick", 0) > 4 or ws.get("health", MAX_HEALTH) < 6,
    "hostile_nearby": lambda ws: ws.get("nearby_hostiles_within_4", False),
    "hunger": lambda ws: ws.get("food", MAX_FOOD) < 6,
}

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

    # !!! KNOWN GAP -- READ BEFORE WIRING REFLEX INTO A LIVE LOOP !!!
    #
    # get_world_state (mc-leaf/primitives.mjs) does NOT yet produce
    # `air`, `fall_distance`, `hp_drop_this_tick`, `nearby_hostiles_within_4`
    # or `threat_position`. It returns only `position`, `health`, `food`,
    # `inventory` and `nearby_entities` (and `nearby_entities` carries a
    # distance but no position, so it cannot supply `threat_position` either).
    #
    # The defensive `.get(key, <danger-absent default>)` access below prevents a
    # crash (KeyError) when check() is handed real leaf data, but it does NOT
    # make those triggers functional: with the real world_state shape, the
    # drowning / falling / hp-drop / hostile-nearby conditions all evaluate to
    # False permanently, because their inputs default to "safe". Only the
    # health < 6 and food < 6 halves of the trigger table actually fire on real
    # data today.
    #
    # A future perception adapter -- extending get_world_state (air via
    # bot.oxygenLevel, fall_distance via bot.entity.velocity/onGround tracking,
    # hp_drop_this_tick via diffing bot.health between ticks, hostiles +
    # threat_position via filtering bot.entities by mob type and exposing
    # e.position) and mapping it into this dict -- is REQUIRED before Reflex can
    # be wired into a live loop and trusted as the safety layer the spec
    # (Section 4) describes.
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
                return ReflexEvent(trigger, _ACTIONS[trigger], pos, threat_position)

        return None

    def tick(self, world_state: dict) -> ReflexEvent | None:
        event = self.check(world_state)
        if event is None:
            return None

        pos = event.position
        flee_target = self._flee_target(pos, event.threat_position)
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
            # consumer -- Director.note_reflex_event, a live loop, a test --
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
