import time

from mc_agent.memory.db import get_connection, run_migrations
from mc_agent.memory.facts import upsert_fact, get_facts, decay_confidence


def _conn(tmp_path):
    conn = get_connection(tmp_path / "test.db")
    run_migrations(conn)
    return conn


def test_upsert_and_get_facts(tmp_path):
    conn = _conn(tmp_path)
    upsert_fact(conn, kind="resource_location", key="iron_ore", value={"x": 1, "y": -12, "z": 3})

    facts = get_facts(conn, kind="resource_location", key="iron_ore")
    assert len(facts) == 1
    assert facts[0]["value_json"]  # stored as JSON text
    assert facts[0]["confidence"] == 1.0


def test_upsert_replaces_existing_key(tmp_path):
    conn = _conn(tmp_path)
    upsert_fact(conn, kind="resource_location", key="iron_ore", value={"x": 1, "y": -12, "z": 3})
    upsert_fact(conn, kind="resource_location", key="iron_ore", value={"x": 9, "y": -8, "z": 3})

    facts = get_facts(conn, kind="resource_location", key="iron_ore")
    assert len(facts) == 1


def test_decay_confidence_lowers_old_facts(tmp_path):
    conn = _conn(tmp_path)
    upsert_fact(conn, kind="danger_zone", key="ravine_1", value={"x": 0, "y": 0, "z": 0})
    old_time = time.time() - (14 * 86400)  # 2 half-lives ago
    conn.execute("UPDATE facts SET last_confirmed_at=? WHERE key='ravine_1'", (old_time,))
    conn.commit()

    decay_confidence(conn, half_life_days=7.0)

    facts = get_facts(conn, kind="danger_zone", key="ravine_1")
    assert facts[0]["confidence"] < 0.5
