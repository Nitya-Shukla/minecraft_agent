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
