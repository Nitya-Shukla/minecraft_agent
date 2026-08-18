from pathlib import Path

MEMORY_DB_PATH = Path.home() / ".mc-agent" / "memory.db"
OMNIROUTE_BASE_URL = "http://localhost:20128/v1"
LEAF_DIR = Path(__file__).resolve().parent.parent.parent / "mc-leaf"
FAST_MODEL = "auto"
