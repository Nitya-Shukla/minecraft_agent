from pathlib import Path
from mc_agent import config

def test_config_values():
    assert config.MEMORY_DB_PATH == Path.home() / ".mc-agent" / "memory.db"
    assert config.OMNIROUTE_BASE_URL == "http://localhost:20128/v1"
    assert config.LEAF_DIR.name == "mc-leaf"
    assert config.FAST_MODEL == "auto"


def test_reflex_loop_tunables():
    # Tick rate is a config value per spec section 4 ("~20 tps") — see the
    # comment in config.py for why the default is 10 Hz, not 20.
    assert config.REFLEX_TICK_HZ > 0
    assert config.REFLEX_TICK_HZ <= 20
    # After a mitigation, the same trigger must not re-fire instantly every
    # tick, or "3 firings within one episode" degenerates into "any danger
    # lasting 3 ticks aborts the episode".
    assert config.REFLEX_RETRIGGER_COOLDOWN >= 1.0
    assert config.REFLEX_STATE_TIMEOUT > 0


def test_leaf_timeouts():
    # Actions (a real pathfind can take a minute) get a much longer budget
    # than a near-instant world-state read.
    assert config.LEAF_ACTION_TIMEOUT > config.WORLD_STATE_TIMEOUT


def test_no_director_settings_remain():
    # The plan/act/observe loop is gone (Hermes is the agent); its knobs must
    # not linger to suggest otherwise.
    assert not [name for name in dir(config) if name.startswith("DIRECTOR")]
