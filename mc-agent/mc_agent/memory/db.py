import sqlite3
from pathlib import Path

from mc_agent.config import MEMORY_DB_PATH

_SCHEMA_PATH = Path(__file__).parent / "schema.sql"

# Schema history, tracked via PRAGMA user_version:
#   v1 — baseline: episodes, facts, skills, failures (schema.sql, frozen).
#   v2 — signature_cache (persistent input -> slug cache for memory/signature.py).
#   v3 — the architectural shrink: episodes, facts and skills DROPPED. Hermes
#        (the agent driving these tools) owns episodic/factual memory and
#        skills natively; mc-agent keeps only the failure index (failures +
#        signature_cache), which Hermes has no structural equivalent of.
#        Existing failure/signature rows are preserved untouched.
#
# To change the schema in the future: bump SCHEMA_VERSION and add a
# {version: sql} entry to _MIGRATIONS. Each entry runs exactly once per
# database, in order, against DBs below that version. schema.sql stays the
# frozen v1 baseline — all later changes (drops included) go here so a
# database's shape is fully determined by its user_version. (Yes, that means
# a brand-new database briefly creates the v1 tables and immediately drops
# them in v3; that trade keeps one migration path for new and old databases
# alike instead of a second "fresh install" schema that can drift.)
SCHEMA_VERSION = 3

_MIGRATIONS: dict[int, str] = {
    2: """
    CREATE TABLE IF NOT EXISTS signature_cache (
        input TEXT PRIMARY KEY,
        slug TEXT NOT NULL,
        created_at REAL
    );
    """,
    3: """
    DROP TABLE IF EXISTS episodes;
    DROP TABLE IF EXISTS facts;
    DROP TABLE IF EXISTS skills;
    """,
}


def get_connection(db_path: Path | None = None) -> sqlite3.Connection:
    path = db_path or MEMORY_DB_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.row_factory = sqlite3.Row
    return conn


def run_migrations(conn: sqlite3.Connection) -> None:
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version > SCHEMA_VERSION:
        raise RuntimeError(
            f"memory database is at schema version {version}, but this code "
            f"only knows up to {SCHEMA_VERSION} — refusing to touch it"
        )

    if version < 1:
        # user_version 0 is either a brand-new database or one created before
        # versioning existed (which already has the v1 tables). schema.sql is
        # pure CREATE ... IF NOT EXISTS, so one idempotent run adopts both
        # cases as the v1 baseline without touching existing data.
        conn.executescript(_SCHEMA_PATH.read_text())
        version = 1

    for step in range(version + 1, SCHEMA_VERSION + 1):
        conn.executescript(_MIGRATIONS[step])

    conn.execute(f"PRAGMA user_version = {int(SCHEMA_VERSION)}")
    conn.commit()
