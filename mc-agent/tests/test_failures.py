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


# ---------------------------------------------------------------------------
# Signature robustness against real (sloppy) models — see mc_agent/memory/
# signature.py. These use scripted fakes, matching the FakeOmniRoute pattern
# above: no live LLM is ever needed.
# ---------------------------------------------------------------------------

import pytest

from mc_agent.memory.signature import SlugNormalizationError


class ScriptedOmniRoute:
    """Returns a fixed response regardless of input, counting calls."""

    def __init__(self, response):
        self.response = response
        self.calls = 0

    def chat(self, messages, model="auto"):
        self.calls += 1
        return self.response


def test_preamble_on_its_own_line_is_ignored():
    client = ScriptedOmniRoute("Sure, the slug is:\nget_wood")
    assert normalize_goal(client, "please get some wood") == "get_wood"


def test_preamble_on_the_same_line_is_ignored():
    client = ScriptedOmniRoute("The slug is: get_wood.")
    assert normalize_goal(client, "please get some wood") == "get_wood"


def test_markdown_fences_and_backticks_are_stripped():
    fenced = ScriptedOmniRoute("```\nget_wood\n```")
    inline = ScriptedOmniRoute("`get_wood`")
    assert normalize_goal(fenced, "please get some wood") == "get_wood"
    assert normalize_goal(inline, "please get some wood") == "get_wood"


def test_case_hyphens_and_trailing_punctuation_are_normalized():
    client = ScriptedOmniRoute("Get-Wood!\n")
    assert normalize_goal(client, "please get some wood") == "get_wood"


def test_none_content_raises_typed_error_not_attributeerror():
    client = ScriptedOmniRoute(None)
    with pytest.raises(SlugNormalizationError):
        normalize_goal(client, "please get some wood")


def test_empty_content_raises_typed_error():
    client = ScriptedOmniRoute("   \n  ")
    with pytest.raises(SlugNormalizationError):
        normalize_goal(client, "please get some wood")


def test_pure_prose_with_no_slug_raises_typed_error():
    client = ScriptedOmniRoute("I'm sorry, I can't help with that request!?!")
    with pytest.raises(SlugNormalizationError):
        normalize_goal(client, "please get some wood")


# --- postambles (review issue 6): cheap models append trailing pleasantries
# as often as leading ones; the previous last-slug-shaped-line rule promoted
# them to signatures ("hope_that_helps"), and the persistent cache made the
# garbage self-consistent -- the exact "decorative normalization" state
# spec section 3 warns about. ---

def test_postamble_prose_is_ignored():
    client = ScriptedOmniRoute("get_wood\n\nHope that helps!")
    assert normalize_goal(client, "please get some wood") == "get_wood"


def test_preamble_and_postamble_together_are_ignored():
    client = ScriptedOmniRoute(
        "Sure, the slug is:\nget_wood\nLet me know if you need anything else!"
    )
    assert normalize_goal(client, "please get some wood") == "get_wood"


def test_fenced_slug_with_postamble_is_extracted():
    client = ScriptedOmniRoute("```\nget_wood\n```\nHope that helps!")
    assert normalize_goal(client, "please get some wood") == "get_wood"


def test_single_word_slug_is_extracted():
    client = ScriptedOmniRoute("wood")
    assert normalize_goal(client, "get some wood") == "wood"


def test_single_word_slug_with_postamble_is_extracted():
    client = ScriptedOmniRoute("wood\nHope that helps!")
    assert normalize_goal(client, "get some wood") == "wood"


def test_overlong_prose_line_is_rejected_by_the_word_cap():
    # The prompt demands <= 5 words; a 10-word sentence, even if it happens
    # to contain no disqualifying punctuation, is prose -- not an answer.
    client = ScriptedOmniRoute(
        "here is a nice short slug just for you today"
    )
    with pytest.raises(SlugNormalizationError):
        normalize_goal(client, "please get some wood")


class FlakyOmniRoute:
    """Simulates OmniRoute's model='auto' routing the same text to different
    providers on different calls: every call returns a *different* slug."""

    def __init__(self):
        self.calls = 0

    def chat(self, messages, model="auto"):
        self.calls += 1
        return f"slug_variant_{self.calls}"


def test_same_client_and_input_always_yield_one_signature_per_run():
    client = FlakyOmniRoute()
    first = normalize_goal(client, "get iron gear")
    second = normalize_goal(client, "get iron gear")
    assert first == second == "slug_variant_1"
    assert client.calls == 1  # cached: the LLM is consulted once per input


def test_cache_key_is_normalized_before_the_llm_call():
    client = FlakyOmniRoute()
    first = normalize_goal(client, "Get   Iron Gear")
    second = normalize_goal(client, "get iron gear\n")
    assert first == second
    assert client.calls == 1


def test_goal_and_approach_share_the_cache_for_identical_text():
    client = FlakyOmniRoute()
    assert normalize_goal(client, "get iron gear") == normalize_approach(client, "get iron gear")
    assert client.calls == 1


def test_conn_backed_cache_survives_across_clients(tmp_path):
    conn = _conn(tmp_path)
    first = normalize_goal(FlakyOmniRoute(), "get iron gear", conn=conn)
    fresh_client = FlakyOmniRoute()  # a "new run": empty per-client cache
    second = normalize_goal(fresh_client, "get iron gear", conn=conn)
    assert first == second
    assert fresh_client.calls == 0  # answered from the signature_cache table


# ---------------------------------------------------------------------------
# Approach-keyed lookup: the structural hard block on the actuator tools.
#
# An actuator call arrives labeled with an approach but NO goal (the tool has
# no goal concept any more — Hermes holds the goal). The block must therefore
# be resolvable from the approach signature alone: hard-blocked under ANY goal
# means refused, and the refusal must carry the prior failures so the agent
# can be told exactly why.
# ---------------------------------------------------------------------------

from mc_agent.memory.failures import lookup_approach_blockers, is_approach_hard_blocked


def test_lookup_approach_blockers_finds_rows_across_goals(tmp_path):
    conn = _conn(tmp_path)
    record_failure(conn, "get_iron_gear", "mine_at_spawn_y11", cause="died to lava", evidence={})
    record_failure(conn, "get_diamonds", "mine_at_spawn_y11", cause="died to lava again", evidence={})
    record_failure(conn, "get_iron_gear", "trade_with_villager", cause="no villager", evidence={})

    rows = lookup_approach_blockers(conn, "mine_at_spawn_y11")
    assert {r["goal_signature"] for r in rows} == {"get_iron_gear", "get_diamonds"}
    assert all(r["approach_signature"] == "mine_at_spawn_y11" for r in rows)


def test_is_approach_hard_blocked_across_any_goal(tmp_path):
    conn = _conn(tmp_path)
    for _ in range(HARD_BLOCK_THRESHOLD):
        record_failure(conn, "get_iron_gear", "mine_at_spawn_y11", cause="died to lava", evidence={})
    record_failure(conn, "get_diamonds", "dig_straight_down", cause="fell in cave", evidence={})

    assert is_approach_hard_blocked(conn, "mine_at_spawn_y11") is True
    assert is_approach_hard_blocked(conn, "dig_straight_down") is False  # 1 < threshold
    assert is_approach_hard_blocked(conn, "never_seen") is False


def test_explain_failure_can_narrow_to_one_approach(tmp_path):
    conn = _conn(tmp_path)
    for _ in range(HARD_BLOCK_THRESHOLD):
        record_failure(conn, "get_iron_gear", "mine_at_spawn_y11", cause="died to lava", evidence={})
    record_failure(conn, "get_iron_gear", "trade_with_villager", cause="no villager", evidence={})

    narrowed = explain_failure(conn, "get_iron_gear", approach_signature="trade_with_villager")
    assert narrowed["times_seen"] == 1
    assert narrowed["hard_blocked"] is False
    assert narrowed["causes"] == ["no villager"]

    aggregate = explain_failure(conn, "get_iron_gear")
    assert aggregate["times_seen"] == HARD_BLOCK_THRESHOLD + 1
    assert aggregate["hard_blocked"] is True
# Concurrency: tool calls can genuinely overlap now that MCP dispatch runs in
# worker threads, so two record_failure calls for the same pair may race. The
# SELECT-then-INSERT/UPDATE inside record_failure must be serialized or two
# racers both miss the SELECT and insert duplicate rows — splitting the count
# across rows and silently deferring the hard block.
# ---------------------------------------------------------------------------

def test_concurrent_record_failure_never_duplicates_the_row(tmp_path):
    import threading

    conn = _conn(tmp_path)
    n = 16
    barrier = threading.Barrier(n)
    errors: list = []

    def worker() -> None:
        barrier.wait()
        try:
            record_failure(conn, "get_wood", "mine_east_block_for_wood",
                           cause="raced", evidence={})
        except Exception as exc:  # pragma: no cover - reported via assert
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    assert not errors, f"concurrent record_failure raised: {errors}"
    blockers = lookup_blockers(conn, "get_wood")
    assert len(blockers) == 1, f"duplicate failure rows: {blockers}"
    assert blockers[0]["times_seen"] == n
