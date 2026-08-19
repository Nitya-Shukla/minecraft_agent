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


# ---------------------------------------------------------------------------
# Schema versioning (PRAGMA user_version)
# ---------------------------------------------------------------------------

from pathlib import Path

from mc_agent.memory.db import SCHEMA_VERSION, search
from mc_agent.memory.episodes import create_episode
from mc_agent.memory.facts import upsert_fact


def _user_version(conn):
    return conn.execute("PRAGMA user_version").fetchone()[0]


def test_fresh_db_is_stamped_with_current_schema_version(tmp_path):
    conn = get_connection(tmp_path / "test.db")
    run_migrations(conn)
    assert _user_version(conn) == SCHEMA_VERSION


def test_migrations_are_idempotent(tmp_path):
    conn = get_connection(tmp_path / "test.db")
    run_migrations(conn)
    eid = create_episode(conn, goal="get wood", plan_json="[]")
    run_migrations(conn)  # second run: must be a no-op, not an error
    assert _user_version(conn) == SCHEMA_VERSION
    assert conn.execute("SELECT goal FROM episodes WHERE id=?", (eid,)).fetchone()[0] == "get wood"


def test_pre_versioning_db_is_adopted_without_data_loss(tmp_path):
    # Simulate a database created before user_version existed: the v1 tables
    # are present (created straight from schema.sql), user_version is 0, and
    # it already holds data.
    conn = get_connection(tmp_path / "test.db")
    schema_v1 = Path("mc_agent/memory/schema.sql").read_text()
    conn.executescript(schema_v1)
    conn.execute(
        "INSERT INTO episodes (goal, plan_json, started_at) VALUES ('get wood', '[]', 1.0)"
    )
    conn.commit()
    assert _user_version(conn) == 0

    run_migrations(conn)

    assert _user_version(conn) == SCHEMA_VERSION
    assert conn.execute("SELECT count(*) FROM episodes").fetchone()[0] == 1


def test_db_from_a_newer_code_version_is_refused(tmp_path):
    conn = get_connection(tmp_path / "test.db")
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    import pytest
    with pytest.raises(RuntimeError):
        run_migrations(conn)


def test_migrations_create_signature_cache_table(tmp_path):
    conn = get_connection(tmp_path / "test.db")
    run_migrations(conn)
    tables = {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    assert "signature_cache" in tables


# ---------------------------------------------------------------------------
# Keyword search over episodes + facts (backs the MCP query_memory tool)
# ---------------------------------------------------------------------------


def _searchable_conn(tmp_path):
    conn = get_connection(tmp_path / "test.db")
    run_migrations(conn)
    create_episode(conn, goal="get iron gear and smelt it", plan_json="[]")
    create_episode(conn, goal="build a shelter before nightfall", plan_json="[]")
    upsert_fact(conn, kind="resource_location", key="iron_ore", value={"x": 1, "y": -12, "z": 3})
    upsert_fact(conn, kind="danger_zone", key="ravine_1", value={"x": 0, "y": 0, "z": 0})
    return conn


def test_search_matches_on_keywords_not_the_whole_string(tmp_path):
    conn = _searchable_conn(tmp_path)
    result = search(conn, "iron gear")
    goals = [e["goal"] for e in result["episodes"]]
    assert "get iron gear and smelt it" in goals
    assert "build a shelter before nightfall" not in goals


def test_search_finds_facts_from_a_question_style_query(tmp_path):
    conn = _searchable_conn(tmp_path)
    result = search(conn, "Where did I find iron?")
    keys = [f["key"] for f in result["facts"]]
    assert "iron_ore" in keys


def test_search_ranks_more_matching_keywords_higher(tmp_path):
    conn = _searchable_conn(tmp_path)
    create_episode(conn, goal="trade iron with villager", plan_json="[]")
    result = search(conn, "iron gear smelt")
    goals = [e["goal"] for e in result["episodes"]]
    assert goals[0] == "get iron gear and smelt it"


def test_search_empty_query_returns_empty_results(tmp_path):
    conn = _searchable_conn(tmp_path)
    assert search(conn, "") == {"episodes": [], "facts": []}
    assert search(conn, "  ?!  ") == {"episodes": [], "facts": []}


def test_search_no_matches_returns_empty_lists(tmp_path):
    conn = _searchable_conn(tmp_path)
    result = search(conn, "netherite beacon")
    assert result == {"episodes": [], "facts": []}


def test_search_special_characters_are_inert(tmp_path):
    conn = _searchable_conn(tmp_path)
    # LIKE wildcards, quotes, and FTS-style operators must neither crash nor
    # act as wildcards/operators.
    result = search(conn, "%_ \"iron\" OR ' AND (gear*) --")
    goals = [e["goal"] for e in result["episodes"]]
    assert "get iron gear and smelt it" in goals
    # a bare "%" query has no keyword content -> no blanket match
    assert search(conn, "%%%") == {"episodes": [], "facts": []}


def test_search_underscore_in_query_is_literal_not_wildcard(tmp_path):
    conn = _searchable_conn(tmp_path)
    create_episode(conn, goal="mineXat spawn test", plan_json="[]")
    create_episode(conn, goal="mine_at spawn test", plan_json="[]")
    result = search(conn, "mine_at")
    goals = [e["goal"] for e in result["episodes"]]
    assert goals == ["mine_at spawn test"]


def test_search_respects_limit(tmp_path):
    conn = get_connection(tmp_path / "test.db")
    run_migrations(conn)
    for i in range(5):
        create_episode(conn, goal=f"get iron batch {i}", plan_json="[]")
    result = search(conn, "iron", limit=2)
    assert len(result["episodes"]) == 2
