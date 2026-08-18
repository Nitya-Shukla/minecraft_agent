from pathlib import Path
from mc_agent import config

def test_config_values():
    assert config.MEMORY_DB_PATH == Path.home() / ".mc-agent" / "memory.db"
    assert config.OMNIROUTE_BASE_URL == "http://localhost:20128/v1"
    assert config.LEAF_DIR.name == "mc-leaf"
    assert config.FAST_MODEL == "auto"
