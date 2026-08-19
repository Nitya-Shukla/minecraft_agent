from mc_agent.reflex import Reflex, TRIGGER_PRIORITY


class FakeLeaf:
    def __init__(self):
        self.calls = []

    def call(self, method, params, timeout=10.0):
        self.calls.append((method, params))
        return {"ok": True}


def _state(**overrides):
    base = {
        "position": {"x": 0, "y": 64, "z": 0},
        "health": 20,
        "food": 20,
        "air": 20,
        "fall_distance": 0,
        "nearby_hostiles_within_4": False,
        "hp_drop_this_tick": 0,
    }
    base.update(overrides)
    return base


def test_no_trigger_returns_none():
    reflex = Reflex(FakeLeaf())
    assert reflex.check(_state()) is None


# The exact return shape of get_world_state in mc-leaf/primitives.mjs. NONE of
# air / fall_distance / hp_drop_this_tick / nearby_hostiles_within_4 /
# threat_position exist here -- see the big comment above Reflex.check().
REAL_WORLD_STATE = {
    "position": {"x": 12.5, "y": 64.0, "z": -30.5},
    "health": 20,
    "food": 20,
    "inventory": [{"name": "oak_log", "count": 3}],
    "nearby_entities": [{"type": "mob", "name": "cow", "distance": 7.2}],
}


def test_check_does_not_crash_on_the_real_get_world_state_shape():
    """The real leaf perception payload must not raise KeyError.

    Before the defensive .get() access, `ws["air"]` raised immediately on this
    dict -- i.e. Reflex would have died on the very first tick of a live loop.
    This does NOT mean the drowning/falling/hostile triggers work on real data;
    they are permanently False until a perception adapter supplies those fields.
    """
    reflex = Reflex(FakeLeaf())
    assert reflex.check(dict(REAL_WORLD_STATE)) is None


def test_tick_does_not_crash_on_the_real_get_world_state_shape():
    leaf = FakeLeaf()
    reflex = Reflex(leaf)
    assert reflex.tick(dict(REAL_WORLD_STATE)) is None
    assert leaf.calls == []


def test_check_still_fires_on_the_fields_real_data_does_carry():
    """health and food ARE produced by get_world_state, so those halves work today."""
    reflex = Reflex(FakeLeaf())

    low_hp = dict(REAL_WORLD_STATE, health=3)
    assert reflex.check(low_hp).trigger == "low_hp_combat"

    starving = dict(REAL_WORLD_STATE, food=2)
    assert reflex.check(starving).trigger == "hunger"


def test_check_returns_none_when_position_is_missing_rather_than_raising():
    """Without a position there is nowhere to flee to; don't invent coordinates."""
    reflex = Reflex(FakeLeaf())
    no_position = {k: v for k, v in REAL_WORLD_STATE.items() if k != "position"}
    no_position["health"] = 1
    assert reflex.check(no_position) is None


def test_hostile_nearby_triggers_retreat():
    reflex = Reflex(FakeLeaf())
    event = reflex.check(_state(nearby_hostiles_within_4=True))
    assert event.trigger == "hostile_nearby"


def test_drowning_outranks_hostile_nearby():
    reflex = Reflex(FakeLeaf())
    event = reflex.check(_state(nearby_hostiles_within_4=True, air=2))
    assert event.trigger == "drowning"
    assert TRIGGER_PRIORITY.index("drowning") < TRIGGER_PRIORITY.index("hostile_nearby")


def test_tick_fires_leaf_primitive_when_triggered(tmp_path):
    leaf = FakeLeaf()
    reflex = Reflex(leaf)
    event = reflex.tick(_state(air=2))
    assert event.trigger == "drowning"
    assert len(leaf.calls) == 1


def test_tick_calls_nothing_when_safe():
    leaf = FakeLeaf()
    reflex = Reflex(leaf)
    event = reflex.tick(_state())
    assert event is None
    assert leaf.calls == []


class RaisingLeaf:
    """A leaf client whose .call() always raises, simulating e.g. a real
    LeafError from mineflayer-pathfinder timing out on complex terrain."""

    def __init__(self):
        self.calls = []

    def call(self, method, params, timeout=10.0):
        self.calls.append((method, params))
        raise RuntimeError("Took too long to decide path to goal!")


def test_tick_returns_event_even_when_leaf_call_raises():
    leaf = RaisingLeaf()
    reflex = Reflex(leaf)

    event = reflex.tick(_state(air=2))

    assert event is not None
    assert event.trigger == "drowning"
    assert len(leaf.calls) == 1
    # No result exists when the call raised, so the field stays None -- as
    # distinct from a call that returned an honest failure (see below).
    assert event.action_result is None


class HonestFailureLeaf:
    """A leaf whose move_to reports the truth: it never got there.

    This is exactly what the real move_to now returns when
    mineflayer-pathfinder resolves goto() with an empty path (Task 17's fix).
    """

    def __init__(self):
        self.calls = []

    def call(self, method, params, timeout=10.0):
        self.calls.append((method, params))
        return {"arrived": False, "position": {"x": 0, "y": 64, "z": 0}}


def test_tick_captures_the_leaf_calls_result_into_the_event():
    """move_to's honesty fix is worthless if tick() throws the result away.

    Before this, tick() called the leaf and discarded the return value, so a
    mitigation that provably did nothing (`arrived: false`) was indistinguishable
    from one that worked.
    """
    leaf = HonestFailureLeaf()
    reflex = Reflex(leaf)

    event = reflex.tick(_state(air=2))

    assert event.trigger == "drowning"
    assert event.action_result == {"arrived": False, "position": {"x": 0, "y": 64, "z": 0}}
    assert event.action_result["arrived"] is False


def test_tick_captures_a_successful_leaf_result_too():
    leaf = FakeLeaf()
    reflex = Reflex(leaf)

    event = reflex.tick(_state(air=2))

    assert event.action_result == {"ok": True}


def _dist(a, b):
    return ((a["x"] - b["x"]) ** 2 + (a["y"] - b["y"]) ** 2 + (a["z"] - b["z"]) ** 2) ** 0.5


def test_flee_with_threat_position_moves_away_from_threat():
    leaf = FakeLeaf()
    reflex = Reflex(leaf)
    bot_pos = {"x": 0, "y": 64, "z": 0}
    threat_pos = {"x": 2, "y": 64, "z": 0}

    event = reflex.tick(
        _state(position=bot_pos, hp_drop_this_tick=10, threat_position=threat_pos)
    )

    assert event.trigger == "low_hp_combat"
    method, params = leaf.calls[0]
    assert method == "move_to"
    # It's not a no-op: the target differs from the bot's current position.
    assert (params["x"], params["y"], params["z"]) != (bot_pos["x"], bot_pos["y"], bot_pos["z"])
    # It actually increases distance from the threat, rather than merely
    # differing from the bot's own position by coincidence.
    assert _dist(params, threat_pos) > _dist(bot_pos, threat_pos)


def test_hostile_nearby_with_threat_position_moves_away_from_threat():
    leaf = FakeLeaf()
    reflex = Reflex(leaf)
    bot_pos = {"x": 10, "y": 64, "z": 10}
    threat_pos = {"x": 10, "y": 64, "z": 12}

    event = reflex.tick(
        _state(position=bot_pos, nearby_hostiles_within_4=True, threat_position=threat_pos)
    )

    assert event.trigger == "hostile_nearby"
    method, params = leaf.calls[0]
    assert method == "move_to"
    assert (params["x"], params["y"], params["z"]) != (bot_pos["x"], bot_pos["y"], bot_pos["z"])
    assert _dist(params, threat_pos) > _dist(bot_pos, threat_pos)


def test_flee_without_threat_position_falls_back_to_vertical_retreat():
    leaf = FakeLeaf()
    reflex = Reflex(leaf)
    bot_pos = {"x": 5, "y": 70, "z": 5}

    event = reflex.tick(_state(position=bot_pos, hp_drop_this_tick=10))

    assert event.trigger == "low_hp_combat"
    assert event.threat_position is None
    method, params = leaf.calls[0]
    assert method == "move_to"
    assert params == {"x": bot_pos["x"], "y": bot_pos["y"] + 3, "z": bot_pos["z"]}


def test_trigger_priority_order_actually_governs_check():
    """Prove TRIGGER_PRIORITY's order is the mechanism, not just a description.

    Reordering a test-local copy and monkeypatching it into the module should
    change which trigger check() reports when two conditions are true at once.
    A hand-written if/elif chain that merely matches TRIGGER_PRIORITY today
    would not respond to this reordering, so this test would catch future
    divergence between the list and the actual dispatch logic.
    """
    import mc_agent.reflex as reflex_module

    original_priority = list(reflex_module.TRIGGER_PRIORITY)
    try:
        # Both "hostile_nearby" and "drowning" conditions are true; with the
        # real priority, drowning outranks hostile_nearby (as already tested).
        # Reverse the list so hostile_nearby is checked before drowning.
        reversed_priority = list(reversed(original_priority))
        reflex_module.TRIGGER_PRIORITY[:] = reversed_priority

        reflex = Reflex(FakeLeaf())
        event = reflex.check(_state(nearby_hostiles_within_4=True, air=2))

        assert event.trigger == "hostile_nearby"
    finally:
        reflex_module.TRIGGER_PRIORITY[:] = original_priority


# ---------------------------------------------------------------------------
# Spec section 4: "HP < 6 -> eat if available, else flee" (review issue 8)
# ---------------------------------------------------------------------------

class PerMethodLeaf:
    """Scripted per-method results; records call order."""

    def __init__(self, results):
        self.results = dict(results)
        self.calls = []

    def call(self, method, params, timeout=10.0):
        self.calls.append((method, params))
        return dict(self.results.get(method, {"ok": True}))

    def methods(self):
        return [m for m, _ in self.calls]


def test_low_hp_alone_eats_first_when_food_is_available():
    leaf = PerMethodLeaf({"eat": {"ate": True, "item": "bread"}})
    reflex = Reflex(leaf)

    event = reflex.tick(_state(health=3))

    assert event.trigger == "low_hp_combat"
    assert event.action_taken == "eat"
    assert leaf.methods() == ["eat"]  # ate successfully: no flee needed
    assert event.action_result == {"ate": True, "item": "bread"}


def test_low_hp_alone_flees_when_no_food_is_available():
    leaf = PerMethodLeaf({"eat": {"ate": False, "item": None}})
    reflex = Reflex(leaf)

    event = reflex.tick(_state(health=3))

    assert event.trigger == "low_hp_combat"
    assert event.action_taken == "flee_to_last_safe_position"
    assert leaf.methods() == ["eat", "move_to"]


def test_low_hp_alone_flees_when_the_eat_call_raises():
    class EatRaisesLeaf(PerMethodLeaf):
        def call(self, method, params, timeout=10.0):
            if method == "eat":
                self.calls.append((method, params))
                raise RuntimeError("leaf hiccup")
            return super().call(method, params, timeout)

    leaf = EatRaisesLeaf({})
    reflex = Reflex(leaf)

    event = reflex.tick(_state(health=3))

    assert event.action_taken == "flee_to_last_safe_position"
    assert leaf.methods() == ["eat", "move_to"]


def test_sudden_hp_drop_flees_immediately_without_trying_to_eat():
    """The spec's other low-HP row: "HP drop >4 in one tick -> flee". Under
    active attack, stopping to chew is the wrong move -- eat only applies to
    the quiet "HP < 6" case."""
    leaf = PerMethodLeaf({})
    reflex = Reflex(leaf)

    event = reflex.tick(_state(hp_drop_this_tick=10))

    assert event.trigger == "low_hp_combat"
    assert event.action_taken == "flee_to_last_safe_position"
    assert leaf.methods() == ["move_to"]


# ===========================================================================
# The ReflexRunner: the thread that makes Reflex an actual safety layer.
# Everything below runs against fakes; the live-server flavor of the
# preemption path lives in tests/integration/test_reflex_chaos.py.
# ===========================================================================

import threading
import time

from mc_agent.reflex import (
    GROUND_UNKNOWN_DISTANCE,
    ReflexRunner,
    enrich_world_state,
)

# The exact shape the rebuilt leaf's get_world_state returns today.
LEAF_STATE = {
    "position": {"x": 0.5, "y": 64.0, "z": 0.5},
    "health": 20,
    "food": 20,
    "air": 20,
    "is_on_ground": True,
    "velocity_y": 0.0,
    "distance_to_ground_below": 0.0,
    "inventory": [],
    "nearby_entities": [],
    "nearby_hostiles": [],
}


def _leaf_state(**overrides):
    state = dict(LEAF_STATE)
    state.update(overrides)
    return state


# ---------------------------------------------------------------------------
# enrich_world_state: raw leaf fields -> the trigger-table fields
# ---------------------------------------------------------------------------

def test_enrich_computes_hp_drop_by_diffing_successive_ticks():
    # The leaf holds no cross-call state by design; the diff is ours to make.
    enriched = enrich_world_state(_leaf_state(health=14), previous_health=20)
    assert enriched["hp_drop_this_tick"] == 6


def test_enrich_first_tick_has_no_previous_health_and_no_drop():
    enriched = enrich_world_state(_leaf_state(health=3), previous_health=None)
    assert enriched["hp_drop_this_tick"] == 0


def test_enrich_healing_is_not_a_drop():
    enriched = enrich_world_state(_leaf_state(health=20), previous_health=10)
    assert enriched["hp_drop_this_tick"] == 0


def test_enrich_maps_nearby_hostiles_to_within_4_and_threat_position():
    hostiles = [
        {"name": "creeper", "position": {"x": 2.0, "y": 64.0, "z": 0.0}, "distance": 2.0},
        {"name": "zombie", "position": {"x": 9.0, "y": 64.0, "z": 0.0}, "distance": 9.0},
    ]
    enriched = enrich_world_state(_leaf_state(nearby_hostiles=hostiles), previous_health=20)
    assert enriched["nearby_hostiles_within_4"] is True
    # Nearest-first per the leaf contract; the nearest is the threat.
    assert enriched["threat_position"] == {"x": 2.0, "y": 64.0, "z": 0.0}


def test_enrich_distant_hostiles_do_not_trip_the_4_block_trigger():
    hostiles = [{"name": "zombie", "position": {"x": 9.0, "y": 64.0, "z": 0.0}, "distance": 9.0}]
    enriched = enrich_world_state(_leaf_state(nearby_hostiles=hostiles), previous_health=20)
    assert enriched["nearby_hostiles_within_4"] is False
    # Still a threat direction worth fleeing from if another trigger fires.
    assert enriched["threat_position"] == {"x": 9.0, "y": 64.0, "z": 0.0}


def test_enrich_maps_falling_physics_to_fall_distance():
    enriched = enrich_world_state(
        _leaf_state(is_on_ground=False, velocity_y=-0.9, distance_to_ground_below=6.0),
        previous_health=20,
    )
    assert enriched["fall_distance"] == 6.0


def test_enrich_null_ground_below_while_falling_means_a_big_fall():
    # distance_to_ground_below is null when nothing solid is within 8 blocks:
    # worse than any measured distance, not safer.
    enriched = enrich_world_state(
        _leaf_state(is_on_ground=False, velocity_y=-0.9, distance_to_ground_below=None),
        previous_health=20,
    )
    assert enriched["fall_distance"] == GROUND_UNKNOWN_DISTANCE
    assert enriched["fall_distance"] > 3


def test_enrich_on_ground_is_never_falling():
    enriched = enrich_world_state(
        _leaf_state(is_on_ground=True, velocity_y=-0.9, distance_to_ground_below=None),
        previous_health=20,
    )
    assert enriched["fall_distance"] == 0


def test_enrich_jumping_up_is_not_falling():
    enriched = enrich_world_state(
        _leaf_state(is_on_ground=False, velocity_y=0.4, distance_to_ground_below=5.0),
        previous_health=20,
    )
    assert enriched["fall_distance"] == 0


def test_enriched_real_leaf_shape_fires_the_drowning_trigger():
    """End-to-end over the adapter: the real leaf shape + air 2 must actually
    reach the drowning trigger that was previously unreachable on real data."""
    reflex = Reflex(FakeLeaf())
    enriched = enrich_world_state(_leaf_state(air=2), previous_health=20)
    event = reflex.check(enriched)
    assert event is not None and event.trigger == "drowning"


# ---------------------------------------------------------------------------
# ReflexRunner ticks
# ---------------------------------------------------------------------------

class ScriptedStateLeaf:
    """get_world_state pops from a script (last state repeats); records all calls."""

    def __init__(self, states):
        self.states = list(states)
        self.calls = []

    def call(self, method, params, timeout=10.0):
        self.calls.append((method, params))
        if method == "get_world_state":
            state = self.states.pop(0) if len(self.states) > 1 else self.states[0]
            if isinstance(state, Exception):
                raise state
            return dict(state)
        if method == "abort":
            return {"aborted": True, "was_active": True}
        return {"arrived": True, "position": {"x": 0, "y": 64, "z": 0}, "aborted": False}

    def method_calls(self, name):
        return [(m, p) for (m, p) in self.calls if m == name]


class FakeObserver:
    def __init__(self):
        self.events = []

    def observe_reflex(self, event):
        self.events.append(event)


def test_tick_once_safe_state_does_nothing():
    leaf = ScriptedStateLeaf([_leaf_state()])
    runner = ReflexRunner(leaf, observer=FakeObserver())
    assert runner.tick_once() is None
    assert leaf.method_calls("abort") == []


def test_tick_once_on_danger_aborts_then_acts_then_notes():
    leaf = ScriptedStateLeaf([_leaf_state(air=2)])
    observer = FakeObserver()
    runner = ReflexRunner(leaf, observer=observer)

    event = runner.tick_once()

    assert event is not None and event.trigger == "drowning"
    # Preemption order is the contract: abort FIRST (so any in-flight
    # actuator primitive resolves aborted:true), then the mitigation.
    methods = [m for m, _ in leaf.calls]
    assert methods.index("abort") < methods.index("move_to")
    assert observer.events and observer.events[0].trigger == "drowning"


def test_hp_drop_over_4_across_two_ticks_fires_low_hp_combat():
    leaf = ScriptedStateLeaf([_leaf_state(health=20), _leaf_state(health=14)])
    observer = FakeObserver()
    runner = ReflexRunner(leaf, observer=observer)

    assert runner.tick_once() is None  # first tick establishes the baseline
    event = runner.tick_once()
    assert event is not None and event.trigger == "low_hp_combat"


def test_same_trigger_within_cooldown_still_mitigates_but_counts_once():
    """SAFETY-CRITICAL (review issue 1): the retrigger cooldown exists so
    one continuous danger counts as one firing, not one per tick. It must
    gate only the count and the observer note. A danger that persists (or
    recurs -- e.g. Hermes walking the bot back toward the creeper 3s after
    the first flee) must still get the full
    abort + mitigation on EVERY tick the condition holds; before this fix,
    tick_once returned before the mitigation and the bot died with the
    safety layer deliberately silent."""
    leaf = ScriptedStateLeaf([_leaf_state(air=2)])
    observer = FakeObserver()
    runner = ReflexRunner(leaf, observer=observer, retrigger_cooldown=60.0)

    first = runner.tick_once()
    second = runner.tick_once()

    assert first is not None and first.counted is True
    # The persisting danger is STILL preempted and mitigated on the second
    # tick -- abort and the surface move_to both fire again...
    assert second is not None and second.trigger == "drowning"
    assert second.counted is False
    assert len(leaf.method_calls("abort")) == 2
    assert len(leaf.method_calls("move_to")) == 2
    # ...but it is only COUNTED once: the observer sees one note, so one
    # continuous danger reads as one firing, not one per tick.
    assert len(observer.events) == 1


def test_cooldown_expiry_makes_the_same_persisting_trigger_count_again():
    leaf = ScriptedStateLeaf([_leaf_state(air=2)])
    observer = FakeObserver()
    runner = ReflexRunner(leaf, observer=observer, retrigger_cooldown=0.05)

    assert runner.tick_once().counted is True
    time.sleep(0.08)  # cooldown elapses while the danger persists
    assert runner.tick_once().counted is True
    assert len(observer.events) == 2


def test_cooldown_zero_lets_the_same_trigger_refire_each_tick():
    leaf = ScriptedStateLeaf([_leaf_state(air=2)])
    observer = FakeObserver()
    runner = ReflexRunner(leaf, observer=observer, retrigger_cooldown=0.0)
    for _ in range(3):
        assert runner.tick_once() is not None
    assert len(observer.events) == 3


def test_tick_once_survives_a_dead_leaf():
    from mc_agent.leaf_client import LeafTimeoutError

    leaf = ScriptedStateLeaf([LeafTimeoutError("'get_world_state' timed out")])
    runner = ReflexRunner(leaf, observer=FakeObserver())
    assert runner.tick_once() is None  # skipped tick, no crash


def test_tick_once_survives_a_raising_observer():
    class ExplodingObserver:
        def observe_reflex(self, event):
            raise RuntimeError("bookkeeping bug")

    leaf = ScriptedStateLeaf([_leaf_state(air=2)])
    runner = ReflexRunner(leaf, observer=ExplodingObserver())
    event = runner.tick_once()
    assert event is not None  # the mitigation still happened


def test_runner_thread_ticks_continuously():
    leaf = ScriptedStateLeaf([_leaf_state()])
    runner = ReflexRunner(leaf, observer=FakeObserver(), tick_hz=200)
    runner.start()
    try:
        time.sleep(0.2)
        assert len(leaf.method_calls("get_world_state")) >= 10
    finally:
        runner._shutdown_for_tests()


def test_runner_reports_liveness_without_offering_a_way_to_stop():
    """is_alive() lets a caller assert the safety loop survived something (the
    smoke test checks it outlives a stopped goal). It is read-only on purpose:
    reporting liveness must not become a lifecycle handle."""
    leaf = ScriptedStateLeaf([_leaf_state()])
    runner = ReflexRunner(leaf, observer=FakeObserver(), tick_hz=200)
    assert runner.is_alive() is False
    runner.start()
    try:
        assert runner.is_alive() is True
    finally:
        runner._shutdown_for_tests()


def test_runner_has_no_mcp_reachable_stop():
    """Spec section 4: reflex is never stoppable, including via the `stop` MCP
    tool. The runner deliberately exposes no stop()/close() control surface."""
    leaf = ScriptedStateLeaf([_leaf_state()])
    runner = ReflexRunner(leaf, observer=FakeObserver())
    assert not hasattr(runner, "stop")
    assert not hasattr(runner, "close")


# ---------------------------------------------------------------------------
# The flagship: reflex preemption of an in-flight actuator call
# ---------------------------------------------------------------------------

class PreemptableLeaf:
    """A leaf whose move_to(x=100,...) genuinely blocks (like a real multi-
    second pathfind) until abort is called, then resolves aborted:true —
    exactly the contract the rebuilt transport + abort primitive provide."""

    def __init__(self):
        self.calls = []
        self._lock = threading.Lock()
        self.abort_event = threading.Event()
        self.move_started = threading.Event()
        self.dangerous = False

    def call(self, method, params, timeout=10.0):
        with self._lock:
            self.calls.append((method, params))
        if method == "get_world_state":
            state = dict(LEAF_STATE)
            if self.dangerous:
                state["air"] = 2
            return state
        if method == "abort":
            self.abort_event.set()
            return {"aborted": True, "was_active": True}
        if method == "move_to" and params.get("x") == 100:
            self.move_started.set()
            aborted = self.abort_event.wait(timeout=8.0)
            if aborted:
                return {"arrived": False, "position": {"x": 3, "y": 64, "z": 3}, "aborted": True}
            return {"arrived": True, "position": params, "aborted": False}
        return {"arrived": True, "position": dict(params), "aborted": False}

    def method_calls(self, name):
        with self._lock:
            return [(m, p) for (m, p) in self.calls if m == name]


def test_reflex_preempts_an_in_flight_actuator_call():
    """The whole point of the concurrent transport: a trigger firing while a
    slow actuator call (issued by Hermes over MCP, here simulated by a plain
    thread) is in flight must abort it, take the mitigation, and record the
    event for get_status to report."""
    leaf = PreemptableLeaf()
    log = FakeObserver()
    runner = ReflexRunner(leaf, observer=log, retrigger_cooldown=60.0)

    results = {}

    def actuate():
        # What the move_to MCP tool does: a blocking leaf call.
        results["move"] = leaf.call("move_to", {"x": 100, "y": 64, "z": 100})

    mover = threading.Thread(target=actuate)
    mover.start()
    try:
        # Wait until the actuator call is genuinely in flight, then make the
        # world dangerous and run a reflex tick from this (different) thread.
        assert leaf.move_started.wait(timeout=5.0)
        leaf.dangerous = True
        event = runner.tick_once()
        leaf.dangerous = False
    finally:
        mover.join(timeout=10.0)

    assert event is not None and event.trigger == "drowning"

    # The in-flight call resolved honestly as aborted, not as success.
    assert results["move"]["aborted"] is True
    assert results["move"]["arrived"] is False

    # The firing reached the observer, so get_status can report it.
    assert log.events and log.events[0].trigger == "drowning"

    # Preemption order held: abort reached the leaf before the mitigation.
    methods = [m for m, _ in leaf.calls]
    abort_idx = methods.index("abort")
    mitigation_idx = next(
        i for i, (m, p) in enumerate(leaf.calls) if m == "move_to" and p.get("x") != 100
    )
    assert abort_idx < mitigation_idx


# ---------------------------------------------------------------------------
# ReflexEventLog: the observer that replaces the Director as the consumer of
# reflex notes. get_status reads recent() back out so Hermes can see what the
# safety layer did while it wasn't looking.
# ---------------------------------------------------------------------------

from mc_agent.reflex import ReflexEvent, ReflexEventLog, event_to_note


def test_event_log_records_counted_firings_via_runner():
    leaf = ScriptedStateLeaf([_leaf_state(air=2)])
    log = ReflexEventLog()
    runner = ReflexRunner(leaf, observer=log)

    runner.tick_once()

    notes = log.recent()
    assert len(notes) == 1
    assert notes[0]["trigger"] == "drowning"
    assert notes[0]["action_taken"] == "surface"
    assert "timestamp" in notes[0] and "position" in notes[0]


def test_event_log_recent_returns_newest_last_and_respects_n():
    log = ReflexEventLog()
    for i in range(4):
        log.observe_reflex(ReflexEvent(
            trigger=f"t{i}", action_taken="a", position={"x": 0, "y": 0, "z": 0}))
    notes = log.recent(n=2)
    assert [e["trigger"] for e in notes] == ["t2", "t3"]


def test_event_log_is_bounded():
    log = ReflexEventLog(maxlen=3)
    for i in range(10):
        log.observe_reflex(ReflexEvent(
            trigger=f"t{i}", action_taken="a", position={"x": 0, "y": 0, "z": 0}))
    assert [e["trigger"] for e in log.recent(n=99)] == ["t7", "t8", "t9"]


def test_event_to_note_is_json_serializable_and_carries_the_action_result():
    import json
    event = ReflexEvent(
        trigger="drowning", action_taken="surface",
        position={"x": 1, "y": 2, "z": 3},
        action_result={"arrived": False, "aborted": True},
    )
    note = event_to_note(event)
    json.dumps(note)  # must not raise
    assert note["action_result"] == {"arrived": False, "aborted": True}
    assert note["trigger"] == "drowning"
