import time

from mc_agent.memory.db import get_connection, run_migrations
from mc_agent.memory.episodes import create_episode, finish_episode, get_episode


def _conn(tmp_path):
    conn = get_connection(tmp_path / "test.db")
    run_migrations(conn)
    return conn


def test_create_and_finish_episode(tmp_path):
    conn = _conn(tmp_path)
    eid = create_episode(conn, goal="get wood", plan_json="[]")
    assert isinstance(eid, int)

    row = get_episode(conn, eid)
    assert row["outcome"] is None
    assert row["goal"] == "get wood"

    finish_episode(conn, eid, outcome="success", death_cause=None, final_state_json="{}")
    row = get_episode(conn, eid)
    assert row["outcome"] == "success"
    assert row["ended_at"] is not None
