# mc-agent/tests/test_director.py
#
# The Director's plan/act/observe loop, its termination guards, the in-loop
# hard-block gate, honest status reporting, and memory writes. Everything runs
# against a scripted fake LLM and a fake leaf — no live infrastructure.

import json
import threading
import time

import pytest

from mc_agent.director import Director
from mc_agent.memory.db import get_connection, run_migrations, search
from mc_agent.memory.episodes import get_episode
from mc_agent.memory.facts import get_facts
from mc_agent.memory.failures import record_failure, lookup_blockers, HARD_BLOCK_THRESHOLD
from mc_agent.omniroute_client import OmniRouteCallFailed
from mc_agent.reflex import ReflexEvent

TERMINAL = {"done", "blocked", "aborted"}

DONE = '{"action": "done", "params": {"success": true, "summary": "finished"}}'


class ScriptedLLM:
    """Answers signature-slug prompts deterministically (mirroring the real
    _SLUG_PROMPT contract) and pops planning responses from a script. A script
    entry may be a string or a callable(messages) -> string. When the script
    runs dry, it answers "done" so a test bug can't hang the loop forever."""

    def __init__(self, responses=()):
        self.responses = list(responses)
        self.planning_calls: list[list[dict]] = []

    def chat(self, messages, model="auto"):
        content = messages[-1]["content"]
        if content.startswith("Reduce the following"):
            text = content.rsplit("\n\n", 1)[-1]
            return text.strip().lower().replace(" ", "_")[:40]
        self.planning_calls.append(messages)
        if not self.responses:
            return DONE
        entry = self.responses.pop(0)
        return entry(messages) if callable(entry) else entry


class FakeLeaf:
    """Records every call; per-method results are configurable."""

    def __init__(self, results=None, world_state=None):
        self.calls: list[tuple[str, dict]] = []
        self.results = dict(results or {})
        self.world_state = world_state if world_state is not None else {
            "position": {"x": 0.5, "y": 64.0, "z": 0.5},
            "health": 20, "food": 20, "air": 20,
            "is_on_ground": True, "velocity_y": 0.0,
            "distance_to_ground_below": 0.0,
            "inventory": [], "nearby_entities": [], "nearby_hostiles": [],
        }

    def call(self, method, params, timeout=10.0):
        self.calls.append((method, params))
        if method == "get_world_state":
            if isinstance(self.world_state, Exception):
                raise self.world_state
            return dict(self.world_state)
        result = self.results.get(method)
        if isinstance(result, Exception):
            raise result
        if result is not None:
            return dict(result)
        defaults = {
            "move_to": {"arrived": True, "position": {"x": 1, "y": 64, "z": 1}, "aborted": False},
            "mine": {"mined": True, "block": "stone", "aborted": False},
            "place": {"placed": True},
            "craft": {"crafted": True, "count": 1},
            "eat": {"ate": True, "item": "bread"},
            "abort": {"aborted": True, "was_active": False},
        }
        return dict(defaults.get(method, {"ok": True}))

    def method_calls(self, name):
        return [(m, p) for (m, p) in self.calls if m == name]


def _director(tmp_path, llm=None, leaf=None, **kwargs):
    conn = get_connection(tmp_path / "test.db")
    run_migrations(conn)
    return Director(
        leaf_client=leaf or FakeLeaf(),
        conn=conn,
        omniroute=llm or ScriptedLLM(),
        **kwargs,
    )


def _wait_terminal(director, goal_id, timeout=10.0):
    deadline = time.monotonic() + timeout
    state = None
    while time.monotonic() < deadline:
        state = director.get_status(goal_id)["state"]
        if state in TERMINAL:
            director.wait(goal_id, timeout=5.0)  # let the thread fully finish
            return state
        time.sleep(0.005)
    raise AssertionError(f"goal never terminated; last state: {state}")


# ---------------------------------------------------------------------------
# set_goal: non-blocking, registry semantics, hard-block via approach_hint
# ---------------------------------------------------------------------------

def test_set_goal_accepts_new_goal_and_returns_a_goal_id(tmp_path):
    director = _director(tmp_path)
    result = director.set_goal("get wood")
    assert result["accepted"] is True
    assert "goal_id" in result
    _wait_terminal(director, result["goal_id"])


def test_set_goal_returns_immediately_while_the_goal_still_runs(tmp_path):
    """Spec section 5: set_goal never blocks — a goal runs minutes to hours."""
    gate = threading.Event()

    def slow_plan(_messages):
        gate.wait(timeout=10)
        return DONE

    director = _director(tmp_path, llm=ScriptedLLM([slow_plan]))
    t0 = time.monotonic()
    result = director.set_goal("get wood")
    elapsed = time.monotonic() - t0

    try:
        assert result["accepted"] is True
        assert elapsed < 2.0  # returned while the planning call is still gated
        assert director.get_status(result["goal_id"])["state"] not in TERMINAL
    finally:
        gate.set()
    _wait_terminal(director, result["goal_id"])


def test_set_goal_rejects_hard_blocked_approach_hint(tmp_path):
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
    _wait_terminal(director, result["goal_id"])


def test_goal_signatures_use_the_persistent_cache(tmp_path):
    """normalize_goal must be passed the connection so signatures survive
    restarts: after one set_goal, the slug must be in signature_cache."""
    director = _director(tmp_path)
    result = director.set_goal("get wood")
    _wait_terminal(director, result["goal_id"])
    rows = director._conn.execute("SELECT input, slug FROM signature_cache").fetchall()
    assert any(r["input"] == "get wood" for r in rows)


# ---------------------------------------------------------------------------
# The plan/act/observe loop itself
# ---------------------------------------------------------------------------

def test_loop_executes_planned_primitives_then_finishes_done(tmp_path):
    llm = ScriptedLLM([
        '{"action": "move_to", "params": {"x": 10, "y": 64, "z": -5}, "approach": "walk to the forest"}',
        '{"action": "mine", "params": {"x": 10, "y": 65, "z": -5}}',
        DONE,
    ])
    leaf = FakeLeaf()
    director = _director(tmp_path, llm=llm, leaf=leaf)

    result = director.set_goal("get wood")
    state = _wait_terminal(director, result["goal_id"])

    assert state == "done"
    move_calls = leaf.method_calls("move_to")
    assert move_calls and move_calls[0][1] == {"x": 10, "y": 64, "z": -5}
    mine_calls = leaf.method_calls("mine")
    assert mine_calls and mine_calls[0][1] == {"x": 10, "y": 65, "z": -5}

    episode = get_episode(director._conn, director._goals[result["goal_id"]].episode_id)
    assert episode["outcome"] == "success"
    final_state = json.loads(episode["final_state_json"])
    assert any(s["action"] == "mine" for s in final_state["steps"])


def test_loop_observes_world_state_every_iteration(tmp_path):
    llm = ScriptedLLM([
        '{"action": "eat", "params": {}}',
        DONE,
    ])
    leaf = FakeLeaf()
    director = _director(tmp_path, llm=llm, leaf=leaf)
    result = director.set_goal("have a snack")
    _wait_terminal(director, result["goal_id"])
    # One get_world_state per planning iteration (2 iterations here), and the
    # observation actually reached the prompt.
    assert len(leaf.method_calls("get_world_state")) >= 2
    first_prompt = llm.planning_calls[0][-1]["content"]
    assert '"health": 20' in first_prompt


def test_done_with_success_false_records_a_failure(tmp_path):
    llm = ScriptedLLM([
        '{"action": "done", "params": {"success": false, "summary": "no diamonds anywhere"}, '
        '"approach": "strip mining"}',
    ])
    director = _director(tmp_path, llm=llm)
    result = director.set_goal("get diamonds")
    state = _wait_terminal(director, result["goal_id"])

    assert state == "done"
    episode = get_episode(director._conn, director._goals[result["goal_id"]].episode_id)
    assert episode["outcome"] == "failure"
    goal_sig = director._normalize_goal("get diamonds")
    blockers = lookup_blockers(director._conn, goal_sig)
    assert blockers, "a declared failure must land in the failure index"


# ---------------------------------------------------------------------------
# The hard-block gate against the approach the planner ACTUALLY chooses
# ---------------------------------------------------------------------------

def test_loop_refuses_hard_blocked_approach_chosen_by_the_planner(tmp_path):
    blocked_action = (
        '{"action": "mine", "params": {"x": 0, "y": 11, "z": 0}, '
        '"approach": "mine at spawn y11"}'
    )
    llm = ScriptedLLM([blocked_action, blocked_action, blocked_action])
    leaf = FakeLeaf()
    director = _director(tmp_path, llm=llm, leaf=leaf)

    goal_sig = director._normalize_goal("get iron gear")
    for _ in range(HARD_BLOCK_THRESHOLD):
        record_failure(director._conn, goal_sig, "mine_at_spawn_y11", cause="died to lava", evidence={})

    result = director.set_goal("get iron gear")  # no approach_hint volunteered
    state = _wait_terminal(director, result["goal_id"])

    # The blocked approach was never executed, and the goal ended blocked.
    assert leaf.method_calls("mine") == []
    assert state == "blocked"
    # The re-prompt named the forbidden approach so the model could avoid it.
    later_prompts = " ".join(m["content"] for call in llm.planning_calls[1:] for m in call)
    assert "mine_at_spawn_y11" in later_prompts


def test_loop_allows_hard_blocked_approach_with_override(tmp_path):
    llm = ScriptedLLM([
        '{"action": "mine", "params": {"x": 0, "y": 11, "z": 0}, "approach": "mine at spawn y11"}',
        DONE,
    ])
    leaf = FakeLeaf()
    director = _director(tmp_path, llm=llm, leaf=leaf)

    goal_sig = director._normalize_goal("get iron gear")
    for _ in range(HARD_BLOCK_THRESHOLD):
        record_failure(director._conn, goal_sig, "mine_at_spawn_y11", cause="died to lava", evidence={})

    result = director.set_goal("get iron gear", override=True)
    state = _wait_terminal(director, result["goal_id"])
    assert state == "done"
    assert leaf.method_calls("mine")


def test_advisory_blockers_below_threshold_reach_the_prompt(tmp_path):
    """Spec section 3: below 3 occurrences failures are advisory context —
    injected into the planning prompt, not a veto."""
    llm = ScriptedLLM([DONE])
    director = _director(tmp_path, llm=llm)
    goal_sig = director._normalize_goal("get iron gear")
    record_failure(director._conn, goal_sig, "mine_at_spawn_y11", cause="died to lava once", evidence={})

    result = director.set_goal("get iron gear")
    _wait_terminal(director, result["goal_id"])

    prompt = llm.planning_calls[0][-1]["content"]
    assert "died to lava once" in prompt
    assert "FORBIDDEN" not in prompt


# ---------------------------------------------------------------------------
# LLM misbehavior in the loop: retry once, then fail the step honestly
# ---------------------------------------------------------------------------

def test_unparseable_output_is_reprompted_once_then_fails_the_step(tmp_path):
    llm = ScriptedLLM([
        "I shall gather wood with great enthusiasm!",  # unparseable
        "Still no JSON, sorry!",                        # reprompt also fails
        DONE,                                           # next iteration succeeds
    ])
    director = _director(tmp_path, llm=llm)
    result = director.set_goal("get wood")
    state = _wait_terminal(director, result["goal_id"])

    assert state == "done"  # one failed step did not kill the goal
    # The second call was a stricter re-prompt containing the bad output.
    reprompt = llm.planning_calls[1][-1]["content"]
    assert "ONLY" in reprompt
    assert "enthusiasm" in reprompt


def test_repeated_unparseable_output_marks_the_goal_blocked(tmp_path):
    llm = ScriptedLLM(["garbage"] * 20)
    director = _director(tmp_path, llm=llm, max_consecutive_failures=3)
    result = director.set_goal("get wood")
    state = _wait_terminal(director, result["goal_id"])

    assert state == "blocked"
    episode = get_episode(director._conn, director._goals[result["goal_id"]].episode_id)
    assert episode["outcome"] == "failure"
    # 3 iterations x (1 attempt + 1 reprompt) = 6 planning calls, no more.
    assert len(llm.planning_calls) == 6


def test_none_content_from_the_llm_does_not_crash_the_loop(tmp_path):
    class NoneThenDone(ScriptedLLM):
        def __init__(self):
            super().__init__([lambda m: None, lambda m: None, DONE])

    director = _director(tmp_path, llm=NoneThenDone())
    result = director.set_goal("get wood")
    assert _wait_terminal(director, result["goal_id"]) == "done"


def test_omniroute_failure_marks_the_goal_blocked(tmp_path):
    class FailingPlansLLM(ScriptedLLM):
        def chat(self, messages, model="auto"):
            content = messages[-1]["content"]
            if content.startswith("Reduce the following"):
                return super().chat(messages, model)
            self.planning_calls.append(messages)
            raise OmniRouteCallFailed("gateway down")

    director = _director(tmp_path, llm=FailingPlansLLM(), max_consecutive_failures=2)
    result = director.set_goal("get wood")
    assert _wait_terminal(director, result["goal_id"]) == "blocked"


# ---------------------------------------------------------------------------
# Termination guards
# ---------------------------------------------------------------------------

def test_max_iterations_guard_terminates_the_loop(tmp_path):
    class CountingLLM(ScriptedLLM):
        def __init__(self):
            super().__init__()
            self.n = 0

        def chat(self, messages, model="auto"):
            content = messages[-1]["content"]
            if content.startswith("Reduce the following"):
                return super().chat(messages, model)
            self.planning_calls.append(messages)
            self.n += 1
            # Vary params so the no-progress guard doesn't trip first.
            return json.dumps({"action": "move_to", "params": {"x": self.n, "y": 64, "z": 0}})

    llm = CountingLLM()
    director = _director(tmp_path, llm=llm, max_iterations=5)
    result = director.set_goal("wander forever")
    state = _wait_terminal(director, result["goal_id"])

    assert state == "blocked"
    assert len(llm.planning_calls) == 5
    episode = get_episode(director._conn, director._goals[result["goal_id"]].episode_id)
    assert episode["outcome"] == "failure"
    assert "iteration" in (episode["death_cause"] or "")


def test_no_progress_guard_stops_identical_repeated_actions(tmp_path):
    same = '{"action": "move_to", "params": {"x": 3, "y": 64, "z": 3}}'
    llm = ScriptedLLM([same] * 30)
    director = _director(tmp_path, llm=llm, max_repeated_actions=4, max_iterations=30)
    result = director.set_goal("get wood")
    state = _wait_terminal(director, result["goal_id"])

    assert state == "blocked"
    assert len(llm.planning_calls) == 4  # stopped at the repeat guard, not the ceiling


def test_consecutive_leaf_failures_mark_the_goal_blocked(tmp_path):
    class WalkingLLM(ScriptedLLM):
        def __init__(self):
            super().__init__()
            self.n = 0

        def chat(self, messages, model="auto"):
            content = messages[-1]["content"]
            if content.startswith("Reduce the following"):
                return super().chat(messages, model)
            self.planning_calls.append(messages)
            self.n += 1
            return json.dumps({"action": "move_to", "params": {"x": self.n, "y": 64, "z": 0},
                               "approach": "walk everywhere"})

    leaf = FakeLeaf(results={"move_to": {"arrived": False, "position": {"x": 0, "y": 64, "z": 0},
                                          "aborted": False}})
    director = _director(tmp_path, llm=WalkingLLM(), leaf=leaf, max_consecutive_failures=3)
    result = director.set_goal("get wood")
    state = _wait_terminal(director, result["goal_id"])

    assert state == "blocked"
    # The repeated step failure landed in the failure index under the approach
    # the planner had declared.
    goal_sig = director._normalize_goal("get wood")
    blockers = lookup_blockers(director._conn, goal_sig)
    assert any(b["approach_signature"] == "walk_everywhere" for b in blockers)


def test_world_state_unavailable_repeatedly_marks_blocked_not_crash(tmp_path):
    from mc_agent.leaf_client import LeafTimeoutError

    leaf = FakeLeaf()
    leaf.world_state = LeafTimeoutError("'get_world_state' timed out after 5.0s")
    director = _director(tmp_path, leaf=leaf, max_consecutive_failures=3,
                         spawn_grace=0.2, spawn_poll=0.02)
    result = director.set_goal("get wood")
    assert _wait_terminal(director, result["goal_id"]) == "blocked"


# ---------------------------------------------------------------------------
# Infra failures are not game failures (spec section 6, review issue 2):
# "Minecraft server down -> Director stops planning WITHOUT marking the goal
# failed". Leaf errors/timeouts, world-state unavailability and OmniRoute
# outages must never write failure-index rows -- those rows feed the
# hard-block guarantee, and junk in them permanently poisons real goals.
# ---------------------------------------------------------------------------

def _assert_infra_abort(director, goal_id, goal_text):
    episode = get_episode(director._conn, director._goals[goal_id].episode_id)
    assert episode["outcome"] == "aborted", episode["outcome"]
    assert "infra" in (episode["death_cause"] or ""), episode["death_cause"]
    goal_sig = director._normalize_goal(goal_text)
    assert lookup_blockers(director._conn, goal_sig) == [], (
        "an infra failure polluted the failure index"
    )


def test_spawn_grace_expiry_aborts_without_failure_record(tmp_path):
    """THE first-live-run scenario: build_director starts the leaf, the bot
    takes seconds to spawn, and a set_goal issued in that window used to burn
    3 `bot_not_spawned` observes in ~0.5s and permanently write a junk
    failure row for a goal that never ran."""
    from mc_agent.leaf_client import LeafError

    llm = ScriptedLLM()
    leaf = FakeLeaf()
    leaf.world_state = LeafError("bot_not_spawned")
    director = _director(tmp_path, llm=llm, leaf=leaf,
                         spawn_grace=0.2, spawn_poll=0.02)

    result = director.set_goal("get wood")
    state = _wait_terminal(director, result["goal_id"])

    assert state == "blocked"
    _assert_infra_abort(director, result["goal_id"], "get wood")
    # The goal never ran: no planning turn was ever burned against a bot
    # that did not exist.
    assert llm.planning_calls == []


def test_goal_waits_out_a_slow_spawn_then_runs_normally(tmp_path):
    """The grace period must actually wait -- a bot that spawns 4 polls in
    gets a completely normal goal run, with zero failure-budget burned."""
    from mc_agent.leaf_client import LeafError

    class SlowSpawnLeaf(FakeLeaf):
        def __init__(self):
            super().__init__()
            self.state_calls = 0

        def call(self, method, params, timeout=10.0):
            if method == "get_world_state":
                self.state_calls += 1
                if self.state_calls <= 4:
                    self.calls.append((method, params))
                    raise LeafError("bot_not_spawned")
            return super().call(method, params, timeout)

    leaf = SlowSpawnLeaf()
    director = _director(tmp_path, llm=ScriptedLLM([DONE]), leaf=leaf,
                         max_consecutive_failures=3,
                         spawn_grace=5.0, spawn_poll=0.01)
    result = director.set_goal("get wood")
    state = _wait_terminal(director, result["goal_id"])

    assert state == "done"
    episode = get_episode(director._conn, director._goals[result["goal_id"]].episode_id)
    assert episode["outcome"] == "success"
    goal_sig = director._normalize_goal("get wood")
    assert lookup_blockers(director._conn, goal_sig) == []


def test_leaf_infra_errors_mid_goal_abort_without_failure_record(tmp_path):
    """Paper dies mid-goal: every move_to raises LeafError. The goal must
    stop (state blocked, episode aborted with an infra cause) WITHOUT
    feeding the failure index -- 'walk to the forest' did not fail, the
    server did."""
    from mc_agent.leaf_client import LeafError

    class WalkingLLM(ScriptedLLM):
        def __init__(self):
            super().__init__()
            self.n = 0

        def chat(self, messages, model="auto"):
            content = messages[-1]["content"]
            if content.startswith("Reduce the following"):
                return super().chat(messages, model)
            self.planning_calls.append(messages)
            self.n += 1
            return json.dumps({"action": "move_to", "params": {"x": self.n, "y": 64, "z": 0},
                               "approach": "walk to the forest"})

    leaf = FakeLeaf(results={"move_to": LeafError("mc-leaf process exited (or was stopped) "
                                                  "while waiting for 'move_to'")})
    director = _director(tmp_path, llm=WalkingLLM(), leaf=leaf,
                         max_consecutive_failures=3)
    result = director.set_goal("get wood")
    state = _wait_terminal(director, result["goal_id"])

    assert state == "blocked"
    _assert_infra_abort(director, result["goal_id"], "get wood")


def test_world_state_loss_mid_goal_aborts_without_failure_record(tmp_path):
    from mc_agent.leaf_client import LeafError

    leaf = FakeLeaf()

    def second(_messages):
        # The server dies right after this planning turn: every later
        # world-state read raises.
        leaf.world_state = LeafError("leaf down, retrying in 4.0s")
        return '{"action": "eat", "params": {}}'

    llm = ScriptedLLM(['{"action": "eat", "params": {}}', second])
    director = _director(tmp_path, llm=llm, leaf=leaf, max_consecutive_failures=3)
    result = director.set_goal("have a snack")
    state = _wait_terminal(director, result["goal_id"])

    assert state == "blocked"
    _assert_infra_abort(director, result["goal_id"], "have a snack")


def test_omniroute_outage_aborts_without_failure_record(tmp_path):
    class FailingPlansLLM(ScriptedLLM):
        def chat(self, messages, model="auto"):
            content = messages[-1]["content"]
            if content.startswith("Reduce the following"):
                return super().chat(messages, model)
            self.planning_calls.append(messages)
            raise OmniRouteCallFailed("gateway down")

    director = _director(tmp_path, llm=FailingPlansLLM(), max_consecutive_failures=2)
    result = director.set_goal("get wood")
    state = _wait_terminal(director, result["goal_id"])

    assert state == "blocked"
    _assert_infra_abort(director, result["goal_id"], "get wood")


def test_game_failures_still_record_failures_after_the_infra_split(tmp_path):
    """Guard the other side of the split: an honest in-game non-success
    (move_to that never arrives) is still a REAL failure that must keep
    feeding the failure index exactly as before."""

    class WalkingLLM(ScriptedLLM):
        def __init__(self):
            super().__init__()
            self.n = 0

        def chat(self, messages, model="auto"):
            content = messages[-1]["content"]
            if content.startswith("Reduce the following"):
                return super().chat(messages, model)
            self.planning_calls.append(messages)
            self.n += 1
            return json.dumps({"action": "move_to", "params": {"x": self.n, "y": 64, "z": 0},
                               "approach": "walk everywhere"})

    leaf = FakeLeaf(results={"move_to": {"arrived": False,
                                         "position": {"x": 0, "y": 64, "z": 0},
                                         "aborted": False}})
    director = _director(tmp_path, llm=WalkingLLM(), leaf=leaf, max_consecutive_failures=3)
    result = director.set_goal("get wood")
    assert _wait_terminal(director, result["goal_id"]) == "blocked"

    episode = get_episode(director._conn, director._goals[result["goal_id"]].episode_id)
    assert episode["outcome"] == "failure"
    goal_sig = director._normalize_goal("get wood")
    assert lookup_blockers(director._conn, goal_sig), "game failures must still be recorded"


# ---------------------------------------------------------------------------
# stop / priority / busy semantics
# ---------------------------------------------------------------------------

def test_stop_marks_episode_aborted_and_aborts_the_leaf(tmp_path):
    gate = threading.Event()

    def gated(_messages):
        gate.wait(timeout=10)
        return DONE

    leaf = FakeLeaf()
    director = _director(tmp_path, llm=ScriptedLLM([gated]))
    director._leaf = leaf  # keep the leaf we inspect

    result = director.set_goal("get wood")
    stop_result = director.stop(result["goal_id"], reason="user requested")
    gate.set()

    assert stop_result["stopped"] is True
    assert director.get_status(result["goal_id"])["state"] == "aborted"
    director.wait(result["goal_id"], timeout=5.0)
    episode = get_episode(director._conn, director._goals[result["goal_id"]].episode_id)
    assert episode["outcome"] == "aborted"
    assert episode["death_cause"] == "user requested"


def test_stop_sends_abort_to_the_leaf(tmp_path):
    gate = threading.Event()
    leaf = FakeLeaf()
    director = _director(tmp_path, llm=ScriptedLLM([lambda m: (gate.wait(10), DONE)[1]]),
                         leaf=leaf)
    result = director.set_goal("get wood")
    director.stop(result["goal_id"])
    gate.set()
    director.wait(result["goal_id"], timeout=5.0)
    assert leaf.method_calls("abort")


def test_stop_with_unknown_goal_id_reports_honestly(tmp_path):
    director = _director(tmp_path)
    result = director.stop("no-such-goal")
    assert result["stopped"] is False
    assert "unknown" in result["reason"].lower()


def test_stop_with_no_goal_id_stops_the_active_goal(tmp_path):
    gate = threading.Event()
    director = _director(tmp_path, llm=ScriptedLLM([lambda m: (gate.wait(10), DONE)[1]]))
    result = director.set_goal("get wood")
    stop_result = director.stop()
    gate.set()
    assert stop_result["stopped"] is True
    assert director.get_status(result["goal_id"])["state"] == "aborted"


def test_second_normal_goal_while_one_is_active_is_refused(tmp_path):
    gate = threading.Event()
    director = _director(tmp_path, llm=ScriptedLLM([lambda m: (gate.wait(10), DONE)[1]]))
    first = director.set_goal("get wood")
    second = director.set_goal("get stone")
    gate.set()

    assert second["accepted"] is False
    assert "busy" in second["reason"].lower()
    _wait_terminal(director, first["goal_id"])


def test_urgent_goal_preempts_the_active_goal(tmp_path):
    gate = threading.Event()
    director = _director(tmp_path, llm=ScriptedLLM([lambda m: (gate.wait(10), DONE)[1], DONE]))
    first = director.set_goal("get wood")
    second = director.set_goal("flee to base", priority="urgent")
    gate.set()

    assert second["accepted"] is True
    assert director.get_status(first["goal_id"])["state"] == "aborted"
    _wait_terminal(director, second["goal_id"])
    episode = get_episode(director._conn, director._goals[first["goal_id"]].episode_id)
    assert episode["outcome"] == "aborted"
    assert "urgent" in (episode["death_cause"] or "")


def test_stop_does_not_hold_the_director_lock_during_the_leaf_abort(tmp_path):
    """Review issue 8: _do_stop used to call _abort_leaf (a synchronous leaf
    round-trip, up to 5s on a sick leaf) while holding Director._lock,
    blocking get_status and reflex bookkeeping for the duration. The abort
    must happen outside the lock."""
    abort_entered = threading.Event()
    release_abort = threading.Event()

    class SlowAbortLeaf(FakeLeaf):
        def call(self, method, params, timeout=10.0):
            if method == "abort":
                abort_entered.set()
                release_abort.wait(timeout=10)
            return super().call(method, params, timeout)

    gate = threading.Event()
    director = _director(tmp_path, llm=ScriptedLLM([lambda m: (gate.wait(10), DONE)[1]]),
                         leaf=SlowAbortLeaf())
    result = director.set_goal("get wood")

    stopper = threading.Thread(target=director.stop, args=(result["goal_id"],))
    stopper.start()
    try:
        assert abort_entered.wait(timeout=5), "stop() never reached the leaf abort"
        # While the abort round-trip is in flight, the Director lock must be
        # free -- get_status and reflex bookkeeping depend on it.
        acquired = director._lock.acquire(timeout=1.0)
        assert acquired, "Director._lock held across the synchronous leaf abort"
        director._lock.release()
    finally:
        release_abort.set()
        gate.set()
    stopper.join(timeout=5)
    assert not stopper.is_alive()
    _wait_terminal(director, result["goal_id"])


# ---------------------------------------------------------------------------
# get_status: real data, honest degradation
# ---------------------------------------------------------------------------

def test_get_status_reports_idle_with_no_goals(tmp_path):
    director = _director(tmp_path)
    status = director.get_status()
    assert status["state"] == "idle"


def test_get_status_reports_real_hp_hunger_position(tmp_path):
    leaf = FakeLeaf()
    leaf.world_state = dict(leaf.world_state, health=13, food=7,
                            position={"x": 4.5, "y": 70.0, "z": -2.5})
    director = _director(tmp_path, leaf=leaf)
    status = director.get_status()
    assert status["hp"] == 13
    assert status["hunger"] == 7
    assert status["position"] == {"x": 4.5, "y": 70.0, "z": -2.5}


def test_get_status_degrades_to_unknown_when_the_leaf_is_dead(tmp_path):
    from mc_agent.leaf_client import LeafError

    leaf = FakeLeaf()
    leaf.world_state = LeafError("mc-leaf process exited")
    director = _director(tmp_path, leaf=leaf)
    status = director.get_status()
    assert status["hp"] == "unknown"
    assert status["hunger"] == "unknown"
    assert status["position"] == "unknown"
    assert status["state"] == "idle"  # degradation, not a crash


def test_get_status_with_unknown_goal_id_gives_an_honest_reason(tmp_path):
    director = _director(tmp_path)
    status = director.get_status("goal-from-before-a-restart")
    assert status["state"] == "idle"
    assert "unknown goal" in status["reason"].lower()
    assert "restart" in status["reason"].lower()


def test_get_status_reports_last_reflex_event(tmp_path):
    gate = threading.Event()
    director = _director(tmp_path, llm=ScriptedLLM([lambda m: (gate.wait(10), DONE)[1]]))
    result = director.set_goal("get wood")
    event = ReflexEvent(trigger="drowning", action_taken="surface",
                        position={"x": 1, "y": 60, "z": 1})
    director.observe_reflex(event)
    status = director.get_status(result["goal_id"])
    gate.set()

    assert status["last_reflex_event"]["trigger"] == "drowning"
    assert status["last_reflex_event"]["action_taken"] == "surface"
    _wait_terminal(director, result["goal_id"])


# ---------------------------------------------------------------------------
# Reflex integration: notes as observations, 3-strikes, danger facts
# ---------------------------------------------------------------------------

def test_reflex_note_reaches_the_next_planning_prompt_as_plain_observation(tmp_path):
    first_planned = threading.Event()
    proceed = threading.Event()

    def first(_messages):
        first_planned.set()
        proceed.wait(timeout=10)
        return '{"action": "eat", "params": {}}'

    llm = ScriptedLLM([first, DONE])
    director = _director(tmp_path, llm=llm)
    result = director.set_goal("get wood")

    assert first_planned.wait(timeout=5)
    director.observe_reflex(ReflexEvent(
        trigger="drowning", action_taken="surface", position={"x": 1, "y": 60, "z": 1},
    ))
    proceed.set()
    _wait_terminal(director, result["goal_id"])

    second_prompt = llm.planning_calls[1][-1]["content"]
    assert "drowning" in second_prompt
    assert "surface" in second_prompt
    # No special-cased branch: the note lives in the same observation voice.
    assert "Recent events observed" in second_prompt


def test_three_identical_reflex_triggers_abort_episode_and_record_failure(tmp_path):
    gate = threading.Event()
    director = _director(tmp_path, llm=ScriptedLLM([lambda m: (gate.wait(10), DONE)[1]]))
    result = director.set_goal("mine straight down")
    goal_id = result["goal_id"]

    for _ in range(3):
        director.note_reflex_event(goal_id, ReflexEvent(
            trigger="hostile_nearby", action_taken="retreat_or_wall",
            position={"x": 0, "y": 0, "z": 0}))
    gate.set()

    assert director.get_status(goal_id)["state"] == "aborted"
    goal_sig = director._normalize_goal("mine straight down")
    blockers = lookup_blockers(director._conn, goal_sig)
    assert any("hostile_nearby" in b["approach_signature"] for b in blockers)
    director.wait(goal_id, timeout=5.0)


def test_note_reflex_event_with_unknown_goal_id_is_noop(tmp_path):
    director = _director(tmp_path)
    for _ in range(5):
        director.note_reflex_event("nonexistent-goal-id", ReflexEvent(
            trigger="hostile_nearby", action_taken="retreat_or_wall",
            position={"x": 0, "y": 0, "z": 0}))
    assert "nonexistent-goal-id" not in director._goals


def test_reflex_events_write_danger_zone_facts(tmp_path):
    first_planned = threading.Event()
    proceed = threading.Event()

    def first(_messages):
        first_planned.set()
        proceed.wait(timeout=10)
        return DONE

    director = _director(tmp_path, llm=ScriptedLLM([first, DONE]))
    result = director.set_goal("get wood")
    assert first_planned.wait(timeout=5)
    director.observe_reflex(ReflexEvent(
        trigger="drowning", action_taken="surface",
        position={"x": 10.7, "y": 60.0, "z": -3.2}))
    proceed.set()
    _wait_terminal(director, result["goal_id"])

    facts = get_facts(director._conn, kind="danger_zone")
    assert facts
    assert "drowning" in facts[0]["key"]


def test_successful_ore_mine_writes_a_resource_location_fact(tmp_path):
    llm = ScriptedLLM([
        '{"action": "mine", "params": {"x": 5, "y": 12, "z": 5}}',
        DONE,
    ])
    leaf = FakeLeaf(results={"mine": {"mined": True, "block": "iron_ore", "aborted": False}})
    director = _director(tmp_path, llm=llm, leaf=leaf)
    result = director.set_goal("get iron")
    _wait_terminal(director, result["goal_id"])

    facts = get_facts(director._conn, kind="resource_location")
    assert any("iron_ore" in f["key"] for f in facts)


def test_plain_stone_mine_does_not_spam_facts(tmp_path):
    llm = ScriptedLLM([
        '{"action": "mine", "params": {"x": 5, "y": 12, "z": 5}}',
        DONE,
    ])
    leaf = FakeLeaf(results={"mine": {"mined": True, "block": "stone", "aborted": False}})
    director = _director(tmp_path, llm=llm, leaf=leaf)
    result = director.set_goal("dig a hole")
    _wait_terminal(director, result["goal_id"])
    assert get_facts(director._conn, kind="resource_location") == []


def test_memory_search_results_reach_the_first_planning_prompt(tmp_path):
    conn_seed_director = _director(tmp_path)
    # Seed a fact that a search for "wood" will find.
    from mc_agent.memory.facts import upsert_fact
    upsert_fact(conn_seed_director._conn, kind="resource_location",
                key="oak_log@100,64,100", value={"note": "big wood forest here"})

    llm = ScriptedLLM([DONE])
    director = Director(leaf_client=FakeLeaf(), conn=conn_seed_director._conn, omniroute=llm)
    result = director.set_goal("get wood")
    _wait_terminal(director, result["goal_id"])

    prompt = llm.planning_calls[0][-1]["content"]
    assert "big wood forest here" in prompt


def test_aborted_leaf_result_is_not_counted_as_a_step_failure(tmp_path):
    """A reflex preemption (aborted: true) is an observation, not a failure —
    it must not push the goal toward the consecutive-failure guard."""
    llm = ScriptedLLM([
        '{"action": "move_to", "params": {"x": 9, "y": 64, "z": 9}}',
        '{"action": "move_to", "params": {"x": 8, "y": 64, "z": 8}}',
        DONE,
    ])
    leaf = FakeLeaf(results={"move_to": {"arrived": False, "position": {"x": 0, "y": 64, "z": 0},
                                          "aborted": True}})
    director = _director(tmp_path, llm=llm, leaf=leaf, max_consecutive_failures=2)
    result = director.set_goal("get wood")
    assert _wait_terminal(director, result["goal_id"]) == "done"
