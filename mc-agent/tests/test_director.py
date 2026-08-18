# mc-agent/tests/test_director.py
from mc_agent.director import Director
from mc_agent.memory.db import get_connection, run_migrations
from mc_agent.memory.failures import record_failure, HARD_BLOCK_THRESHOLD
from mc_agent.reflex import ReflexEvent


class FakeOmniRoute:
    def chat(self, messages, model="auto"):
        # NOTE: the brief's original fake truncated the *whole* message content
        # to messages[-1]["content"][:40]. That collides with the real
        # _SLUG_PROMPT in mc_agent/memory/signature.py (Task 13), which puts
        # ~180 chars of fixed instructional boilerplate *before* {text} — so a
        # blind [:40] truncation always yields the same constant slug
        # ("reduce_the_following_to_a_short_lowercas") no matter what goal or
        # approach text is passed in, silently defeating the hard-block test
        # below (it can never distinguish "get iron gear" from "get wood").
        # This extracts the actual appended text (after the prompt's "\n\n"
        # separator) before slugifying, so the fake behaves as originally
        # intended: a deterministic, input-reflecting slug.
        content = messages[-1]["content"]
        text = content.rsplit("\n\n", 1)[-1]
        return text.strip().lower().replace(" ", "_")[:40]


class FakeLeaf:
    def call(self, method, params, timeout=10.0):
        return {"ok": True}


def _director(tmp_path):
    conn = get_connection(tmp_path / "test.db")
    run_migrations(conn)
    return Director(leaf_client=FakeLeaf(), conn=conn, omniroute=FakeOmniRoute())


def test_set_goal_accepts_new_goal(tmp_path):
    director = _director(tmp_path)
    result = director.set_goal("get wood")
    assert result["accepted"] is True
    assert "goal_id" in result


def test_set_goal_rejects_hard_blocked_approach(tmp_path):
    director = _director(tmp_path)
    goal_sig = director._normalize_goal("get iron gear")
    for _ in range(HARD_BLOCK_THRESHOLD):
        record_failure(director._conn, goal_sig, "mine_at_spawn_y11", cause="died to lava", evidence={})

    result = director.set_goal("get iron gear", approach_hint="mine at spawn y11")
    assert result["accepted"] is False
    assert "blocked" in result["reason"].lower()


def test_set_goal_override_bypasses_hard_block(tmp_path):
    director = _director(tmp_path)
    goal_sig = director._normalize_goal("get iron gear")
    for _ in range(HARD_BLOCK_THRESHOLD):
        record_failure(director._conn, goal_sig, "mine_at_spawn_y11", cause="died to lava", evidence={})

    result = director.set_goal("get iron gear", approach_hint="mine at spawn y11", override=True)
    assert result["accepted"] is True


def test_get_status_reports_idle_with_no_goals(tmp_path):
    director = _director(tmp_path)
    status = director.get_status()
    assert status["state"] == "idle"


def test_stop_marks_episode_aborted(tmp_path):
    director = _director(tmp_path)
    result = director.set_goal("get wood")
    stop_result = director.stop(result["goal_id"], reason="user requested")
    assert stop_result["stopped"] is True
    status = director.get_status(result["goal_id"])
    assert status["state"] == "aborted"


def test_three_identical_reflex_triggers_abort_episode(tmp_path):
    director = _director(tmp_path)
    result = director.set_goal("mine straight down")
    goal_id = result["goal_id"]

    for _ in range(3):
        event = ReflexEvent(trigger="hostile_nearby", action_taken="retreat_or_wall", position={"x": 0, "y": 0, "z": 0})
        director.note_reflex_event(goal_id, event)

    status = director.get_status(goal_id)
    assert status["state"] == "aborted"


def test_note_reflex_event_with_unknown_goal_id_is_noop(tmp_path):
    director = _director(tmp_path)

    # An unknown goal_id should never raise, including across repeated calls
    # that would otherwise cross REFLEX_ABORT_THRESHOLD and hit the
    # unguarded self._goal_to_episode[goal_id] lookup.
    for _ in range(5):
        event = ReflexEvent(trigger="hostile_nearby", action_taken="retreat_or_wall", position={"x": 0, "y": 0, "z": 0})
        director.note_reflex_event("nonexistent-goal-id", event)

    # No stray entry should have been created for the unknown goal_id either.
    assert "nonexistent-goal-id" not in director._reflex_counts
