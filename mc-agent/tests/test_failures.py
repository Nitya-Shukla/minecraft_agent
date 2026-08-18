# mc-agent/tests/test_failures.py
from mc_agent.memory.db import get_connection, run_migrations
from mc_agent.memory.failures import (
    record_failure, lookup_blockers, is_hard_blocked, explain_failure, HARD_BLOCK_THRESHOLD,
)
from mc_agent.memory.signature import normalize_goal, normalize_approach


class FakeOmniRoute:
    """Deterministic stand-in: lowercases and strips to fake a real slugify LLM call."""
    def chat(self, messages, model="auto"):
        text = messages[-1]["content"]
        return text.strip().lower().replace(" ", "_")


def _conn(tmp_path):
    conn = get_connection(tmp_path / "test.db")
    run_migrations(conn)
    return conn


def test_normalize_goal_is_deterministic_for_the_fake_client():
    client = FakeOmniRoute()
    assert normalize_goal(client, "Get Iron Gear") == normalize_approach(client, "get iron gear")


class MessyOmniRoute:
    """Simulates an LLM that doesn't cleanly follow the slug-formatting instructions:
    wraps the tidy fake's answer but adds mixed case, trailing punctuation, and a
    trailing newline (e.g. "get_iron_gear" -> "Get_Iron_Gear.\n")."""
    def chat(self, messages, model="auto"):
        clean = FakeOmniRoute().chat(messages)
        return clean.title() + ".\n"


def test_normalize_goal_cleans_up_messy_llm_output():
    tidy_client = FakeOmniRoute()
    messy_client = MessyOmniRoute()
    goal = "Get Iron Gear"
    assert normalize_goal(messy_client, goal) == normalize_goal(tidy_client, goal)


def test_record_failure_increments_times_seen(tmp_path):
    conn = _conn(tmp_path)
    record_failure(conn, "get_iron_gear", "mine_at_spawn_y11", cause="died to lava", evidence={})
    record_failure(conn, "get_iron_gear", "mine_at_spawn_y11", cause="died to lava again", evidence={})

    blockers = lookup_blockers(conn, "get_iron_gear")
    assert len(blockers) == 1
    assert blockers[0]["times_seen"] == 2


def test_hard_block_after_threshold(tmp_path):
    conn = _conn(tmp_path)
    for _ in range(HARD_BLOCK_THRESHOLD):
        record_failure(conn, "get_iron_gear", "mine_at_spawn_y11", cause="died to lava", evidence={})

    assert is_hard_blocked(conn, "get_iron_gear", "mine_at_spawn_y11") is True
    assert is_hard_blocked(conn, "get_iron_gear", "some_other_approach") is False


def test_below_threshold_is_advisory_only(tmp_path):
    conn = _conn(tmp_path)
    record_failure(conn, "get_iron_gear", "mine_at_spawn_y11", cause="died to lava", evidence={})

    assert is_hard_blocked(conn, "get_iron_gear", "mine_at_spawn_y11") is False


def test_explain_failure_reports_hard_blocked_flag(tmp_path):
    conn = _conn(tmp_path)
    for _ in range(HARD_BLOCK_THRESHOLD):
        record_failure(conn, "get_iron_gear", "mine_at_spawn_y11", cause="died to lava", evidence={})

    summary = explain_failure(conn, "get_iron_gear")
    assert summary["hard_blocked"] is True
    assert summary["times_seen"] == HARD_BLOCK_THRESHOLD
    assert "died to lava" in summary["causes"]
