from mc_agent.memory.db import get_connection, run_migrations
from mc_agent.memory.skills import promote_skill, get_skill, list_skills


def _conn(tmp_path):
    conn = get_connection(tmp_path / "test.db")
    run_migrations(conn)
    return conn


def test_promote_new_skill(tmp_path):
    conn = _conn(tmp_path)
    promote_skill(conn, name="craft_iron_pickaxe", preconditions={"has": ["iron_ingot", "stick"]}, code="/* js */")

    skill = get_skill(conn, "craft_iron_pickaxe")
    assert skill["verified_count"] == 1
    assert skill["preconditions_json"]


def test_promote_existing_skill_bumps_verified_count(tmp_path):
    conn = _conn(tmp_path)
    promote_skill(conn, name="mine_iron", preconditions={}, code="/* js */")
    promote_skill(conn, name="mine_iron", preconditions={}, code="/* js v2 */")

    skill = get_skill(conn, "mine_iron")
    assert skill["verified_count"] == 2
    assert skill["code"] == "/* js v2 */"


def test_list_skills_returns_all(tmp_path):
    conn = _conn(tmp_path)
    promote_skill(conn, name="a", preconditions={}, code="x")
    promote_skill(conn, name="b", preconditions={}, code="y")

    names = {s["name"] for s in list_skills(conn)}
    assert names == {"a", "b"}
