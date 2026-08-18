from mc_agent.memory.db import get_connection, run_migrations


def test_migrations_create_all_tables(tmp_path):
    conn = get_connection(tmp_path / "test.db")
    run_migrations(conn)
    tables = {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    assert {"episodes", "facts", "skills", "failures"} <= tables


def test_wal_mode_enabled(tmp_path):
    conn = get_connection(tmp_path / "test.db")
    mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    assert mode.lower() == "wal"
