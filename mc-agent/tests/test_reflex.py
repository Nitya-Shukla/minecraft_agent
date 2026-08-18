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
