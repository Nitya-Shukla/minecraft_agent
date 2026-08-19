"""Memory DB: connection, schema versioning, and the v3 shrink migration.

v3 is the architectural-simplification migration: Hermes owns episodic/factual
memory and skills natively now, so mc-agent's `episodes`, `facts` and `skills`
tables are dropped. `failures` and `signature_cache` (the failure index — the
one store Hermes has no equivalent of) must survive WITH their contents: there
is a real production DB at ~/.mc-agent/memory.db holding live failure rows.
"""

import sqlite3
from pathlib import Path

import pytest

from mc_agent.memory.db import SCHEMA_VERSION, get_connection, run_migrations


def _user_version(conn):
    return conn.execute("PRAGMA user_version").fetchone()[0]


def _tables(conn):
    return {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }


def test_migrations_create_only_the_kept_tables(tmp_path):
    conn = get_connection(tmp_path / "test.db")
    run_migrations(conn)
    tables = _tables(conn)
    assert "failures" in tables
    assert "signature_cache" in tables
    # The stores Hermes replaces must NOT exist on a fresh database.
    assert not {"episodes", "facts", "skills"} & tables


def test_wal_mode_enabled(tmp_path):
    conn = get_connection(tmp_path / "test.db")
    mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    assert mode.lower() == "wal"


def test_fresh_db_is_stamped_with_current_schema_version(tmp_path):
    conn = get_connection(tmp_path / "test.db")
    run_migrations(conn)
    assert _user_version(conn) == SCHEMA_VERSION


def test_migrations_are_idempotent(tmp_path):
    conn = get_connection(tmp_path / "test.db")
    run_migrations(conn)
    conn.execute(
        "INSERT INTO failures (goal_signature, approach_signature, cause, occurred_at) "
        "VALUES ('get_wood', 'punch_bedrock', 'impossible', 1.0)"
    )
    conn.commit()
    run_migrations(conn)  # second run: must be a no-op, not an error
    assert _user_version(conn) == SCHEMA_VERSION
    assert conn.execute("SELECT count(*) FROM failures").fetchone()[0] == 1


def test_db_from_a_newer_code_version_is_refused(tmp_path):
    conn = get_connection(tmp_path / "test.db")
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    with pytest.raises(RuntimeError):
        run_migrations(conn)


# ---------------------------------------------------------------------------
# The v3 shrink migration against real old-shape databases with data in them.
# ---------------------------------------------------------------------------

def _make_v2_db_with_data(path: Path) -> sqlite3.Connection:
    """Build a database shaped exactly like production before this change:
    the frozen v1 baseline (episodes/facts/skills/failures) plus the v2
    signature_cache, stamped user_version=2, with live rows in every table —
    including a failure row mirroring the genuine one in ~/.mc-agent/memory.db
    (get_wood / mine_east_block_for_wood)."""
    conn = get_connection(path)
    schema_v1 = (Path(__file__).parent.parent / "mc_agent" / "memory" / "schema.sql").read_text()
    conn.executescript(schema_v1)
    conn.executescript(
        "CREATE TABLE IF NOT EXISTS signature_cache ("
        " input TEXT PRIMARY KEY, slug TEXT NOT NULL, created_at REAL);"
    )
    conn.execute(
        "INSERT INTO episodes (goal, plan_json, started_at) VALUES ('get wood', '[]', 1.0)"
    )
    conn.execute(
        "INSERT INTO facts (kind, key, value_json, last_confirmed_at) "
        "VALUES ('resource_location', 'iron_ore', '{}', 1.0)"
    )
    conn.execute(
        "INSERT INTO skills (name, preconditions_json, code) VALUES ('mine_iron', '{}', 'x')"
    )
    conn.execute(
        "INSERT INTO failures (goal_signature, approach_signature, cause, evidence_json, "
        "occurred_at, times_seen) VALUES ('get_wood', 'mine_east_block_for_wood', "
        "'mine reported success but no log entered inventory', '{}', 2.0, 1)"
    )
    conn.execute(
        "INSERT INTO signature_cache (input, slug, created_at) "
        "VALUES ('get wood', 'get_wood', 2.0)"
    )
    conn.execute("PRAGMA user_version = 2")
    conn.commit()
    return conn


def test_v3_drops_the_hermes_replaced_tables(tmp_path):
    conn = _make_v2_db_with_data(tmp_path / "old.db")
    run_migrations(conn)
    tables = _tables(conn)
    assert not {"episodes", "facts", "skills"} & tables
    assert _user_version(conn) == SCHEMA_VERSION


def test_v3_preserves_failure_rows_and_signature_cache_contents(tmp_path):
    conn = _make_v2_db_with_data(tmp_path / "old.db")
    run_migrations(conn)

    row = conn.execute("SELECT * FROM failures").fetchone()
    assert row["goal_signature"] == "get_wood"
    assert row["approach_signature"] == "mine_east_block_for_wood"
    assert row["cause"] == "mine reported success but no log entered inventory"
    assert row["times_seen"] == 1

    cached = conn.execute("SELECT slug FROM signature_cache WHERE input='get wood'").fetchone()
    assert cached[0] == "get_wood"


def test_v3_keeps_the_failures_goal_index(tmp_path):
    conn = _make_v2_db_with_data(tmp_path / "old.db")
    run_migrations(conn)
    indexes = {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")
    }
    assert "idx_failures_goal" in indexes


def test_pre_versioning_v1_db_migrates_all_the_way_to_v3(tmp_path):
    """A database created before user_version existed (v1 tables, version 0,
    real data) must be adopted and carried through every migration."""
    conn = get_connection(tmp_path / "ancient.db")
    schema_v1 = (Path(__file__).parent.parent / "mc_agent" / "memory" / "schema.sql").read_text()
    conn.executescript(schema_v1)
    conn.execute(
        "INSERT INTO failures (goal_signature, approach_signature, cause, occurred_at) "
        "VALUES ('get_wood', 'mine_east_block_for_wood', 'no log', 1.0)"
    )
    conn.commit()
    assert _user_version(conn) == 0

    run_migrations(conn)

    assert _user_version(conn) == SCHEMA_VERSION
    tables = _tables(conn)
    assert "failures" in tables and "signature_cache" in tables
    assert not {"episodes", "facts", "skills"} & tables
    assert conn.execute("SELECT count(*) FROM failures").fetchone()[0] == 1
