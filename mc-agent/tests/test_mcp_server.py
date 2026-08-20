"""The fine-grained MCP tool surface.

Hermes is the agent (plan/act/observe, memory, skills all live there); this
server is tools. Tests drive the actual registered handlers (tools/list and
tools/call via Server.add_request_handler), the same way a real MCP client
reaches them — the dispatch, schema, and error-shape guarantees are the
product, not an implementation detail.
"""

import asyncio
import json
import threading

import pytest

from mc_agent import mcp_server
from mc_agent.leaf_client import LeafError
from mc_agent.memory.db import get_connection, run_migrations
from mc_agent.memory.failures import HARD_BLOCK_THRESHOLD
from mc_agent.reflex import ReflexEvent, ReflexEventLog
from mcp.server.context import ServerRequestContext
from mcp.types import CallToolRequestParams, PaginatedRequestParams

EXPECTED_TOOLS = {
    # actuators
    "move_to", "mine", "place", "craft", "eat",
    # perception
    "get_world_state", "find_blocks",
    # safety/state
    "get_status", "abort",
    # failure index
    "record_failure", "explain_failure", "is_blocked",
}

ACTUATORS = ["move_to", "mine", "place", "craft", "eat"]

WORLD_STATE = {
    "position": {"x": 0.5, "y": 64.0, "z": 0.5},
    "health": 17,
    "food": 14,
    "air": 20,
    "is_on_ground": True,
    "velocity_y": 0.0,
    "distance_to_ground_below": 0.0,
    "inventory": [{"name": "oak_log", "count": 3}],
    "nearby_entities": [{"type": "mob", "name": "cow", "distance": 7.2}],
    "nearby_hostiles": [],
    "notable_blocks": {"oak_log": 12},
}

FIND_BLOCKS_RESULT = {
    "blocks": [
        {"name": "oak_log", "position": {"x": 3, "y": 65, "z": -2}, "distance": 4.1},
    ],
    "unknown_names": ["not_a_block"],
}


class FakeLeaf:
    """Records calls; returns canned per-method results or raises a scripted error."""

    def __init__(self):
        self.calls = []
        self.raise_error: Exception | None = None
        self.results = {
            "get_world_state": WORLD_STATE,
            "find_blocks": FIND_BLOCKS_RESULT,
            "move_to": {"arrived": True, "position": {"x": 1, "y": 64, "z": 1}, "aborted": False},
            "mine": {"mined": True, "block": "oak_log", "aborted": False},
            "place": {"placed": True},
            "craft": {"crafted": 4, "item": "oak_planks"},
            "eat": {"ate": False, "reason": "no food in inventory"},
            "abort": {"aborted": True, "was_active": True},
        }

    def call(self, method, params, timeout=10.0):
        self.calls.append((method, params, timeout))
        if self.raise_error is not None:
            raise self.raise_error
        return self.results[method]

    def method_calls(self, name):
        return [(m, p) for (m, p, _t) in self.calls if m == name]


class FakeOmniRoute:
    """Deterministic slugifier standing in for the normalization LLM."""

    def __init__(self):
        self.calls = 0

    def chat(self, messages, model="auto"):
        self.calls += 1
        text = messages[-1]["content"].rsplit("\n\n", 1)[-1]
        return text.strip().lower().replace(" ", "_")[:60]


def _deps(tmp_path, leaf=None, reflex_log=None):
    conn = get_connection(tmp_path / "test.db")
    run_migrations(conn)
    return mcp_server.ToolDeps(
        leaf=leaf or FakeLeaf(),
        conn=conn,
        omniroute=FakeOmniRoute(),
        reflex_log=reflex_log if reflex_log is not None else ReflexEventLog(),
    )


def _fake_ctx(method: str) -> ServerRequestContext:
    return ServerRequestContext(
        session=None, lifespan_context={}, protocol_version="2026-06-18", method=method,
    )


def _call(deps, name, arguments):
    server = mcp_server.build_server(deps)
    entry = server.get_request_handler("tools/call")
    return asyncio.run(
        entry.handler(_fake_ctx("tools/call"),
                      CallToolRequestParams(name=name, arguments=arguments))
    )


def _payload(result):
    assert result.is_error is not True, result.content[0].text
    return json.loads(result.content[0].text)


# ---------------------------------------------------------------------------
# The tool list
# ---------------------------------------------------------------------------

def test_build_server_registers_exactly_the_new_tool_surface(tmp_path):
    server = mcp_server.build_server(_deps(tmp_path))
    entry = server.get_request_handler("tools/list")
    result = asyncio.run(entry.handler(_fake_ctx("tools/list"), PaginatedRequestParams()))
    assert {t.name for t in result.tools} == EXPECTED_TOOLS


def test_every_actuator_declares_the_optional_approach_label(tmp_path):
    for tool in mcp_server._TOOL_DEFINITIONS:
        if tool.name in ACTUATORS:
            props = tool.input_schema["properties"]
            assert "approach" in props, f"{tool.name} must accept an approach label"
            assert "approach" not in tool.input_schema.get("required", [])
            # The guarantee is label-dependent; the description must say so
            # where a tool-calling agent will actually read it.
            assert "block" in props["approach"]["description"].lower()


# ---------------------------------------------------------------------------
# Actuators: thin pass-throughs returning the leaf's honest result verbatim
# ---------------------------------------------------------------------------

def test_move_to_passes_through_the_leaf_result_verbatim(tmp_path):
    deps = _deps(tmp_path)
    payload = _payload(_call(deps, "move_to", {"x": 1, "y": 64, "z": 1}))
    assert payload == deps.leaf.results["move_to"]
    assert deps.leaf.method_calls("move_to") == [("move_to", {"x": 1, "y": 64, "z": 1})]


def test_actuators_use_the_long_action_timeout(tmp_path):
    from mc_agent import config
    deps = _deps(tmp_path)
    _call(deps, "move_to", {"x": 1, "y": 64, "z": 1})
    (_m, _p, timeout) = deps.leaf.calls[0]
    assert timeout == config.LEAF_ACTION_TIMEOUT


def test_mine_and_place_and_craft_and_eat_pass_through(tmp_path):
    deps = _deps(tmp_path)
    assert _payload(_call(deps, "mine", {"x": 2, "y": 60, "z": 2})) == deps.leaf.results["mine"]
    assert _payload(_call(deps, "place", {"x": 2, "y": 60, "z": 2, "item": "dirt"})) == deps.leaf.results["place"]
    assert _payload(_call(deps, "craft", {"item": "oak_planks", "count": 4})) == deps.leaf.results["craft"]
    assert _payload(_call(deps, "eat", {})) == deps.leaf.results["eat"]
    assert deps.leaf.method_calls("place") == [("place", {"x": 2, "y": 60, "z": 2, "item": "dirt"})]
    assert deps.leaf.method_calls("craft") == [("craft", {"item": "oak_planks", "count": 4})]


def test_the_approach_label_is_not_forwarded_to_the_leaf(tmp_path):
    """`approach` is a failure-index label, not a leaf parameter — leaking it
    would make the leaf reject the call as unknown params."""
    deps = _deps(tmp_path)
    _call(deps, "move_to", {"x": 1, "y": 64, "z": 1, "approach": "walk to the tree"})
    assert deps.leaf.method_calls("move_to") == [("move_to", {"x": 1, "y": 64, "z": 1})]


# ---------------------------------------------------------------------------
# Perception
# ---------------------------------------------------------------------------

def test_get_world_state_returns_the_full_leaf_payload_verbatim(tmp_path):
    deps = _deps(tmp_path)
    payload = _payload(_call(deps, "get_world_state", {}))
    assert payload == WORLD_STATE  # including notable_blocks, untouched


def test_find_blocks_passes_params_through_and_returns_the_pinned_contract(tmp_path):
    deps = _deps(tmp_path)
    payload = _payload(_call(deps, "find_blocks",
                             {"names": ["oak_log", "not_a_block"], "radius": 48, "count": 8}))
    assert payload == FIND_BLOCKS_RESULT  # blocks + unknown_names, unreshaped
    assert deps.leaf.method_calls("find_blocks") == [
        ("find_blocks", {"names": ["oak_log", "not_a_block"], "radius": 48, "count": 8})
    ]


def test_find_blocks_omits_absent_optionals_so_leaf_defaults_apply(tmp_path):
    deps = _deps(tmp_path)
    _payload(_call(deps, "find_blocks", {"names": "oak_log"}))
    assert deps.leaf.method_calls("find_blocks") == [("find_blocks", {"names": "oak_log"})]


# ---------------------------------------------------------------------------
# get_status: slim — hp, hunger, position, recent reflex events. No goals.
# ---------------------------------------------------------------------------

def test_get_status_reports_hp_hunger_position_and_reflex_events(tmp_path):
    log = ReflexEventLog()
    log.observe_reflex(ReflexEvent(
        trigger="drowning", action_taken="surface",
        position={"x": 0, "y": 64, "z": 0},
        action_result={"arrived": True},
    ))
    deps = _deps(tmp_path, reflex_log=log)

    payload = _payload(_call(deps, "get_status", {}))

    assert payload["hp"] == 17
    assert payload["hunger"] == 14
    assert payload["position"] == {"x": 0.5, "y": 64.0, "z": 0.5}
    assert len(payload["reflex_events"]) == 1
    assert payload["reflex_events"][0]["trigger"] == "drowning"
    # No goal/episode state exists any more — there are no goals here.
    assert "state" not in payload and "current_step" not in payload


def test_get_status_degrades_to_unknown_on_a_dead_leaf(tmp_path):
    leaf = FakeLeaf()
    leaf.raise_error = LeafError("leaf down, retrying in 4.0s")
    deps = _deps(tmp_path, leaf=leaf)

    payload = _payload(_call(deps, "get_status", {}))

    assert payload["hp"] == "unknown"
    assert payload["hunger"] == "unknown"
    assert payload["position"] == "unknown"
    assert payload["reflex_events"] == []


# ---------------------------------------------------------------------------
# abort: the stop button (finding: no way to stop an in-flight action)
# ---------------------------------------------------------------------------

def test_abort_passes_through_the_leaf_result_verbatim(tmp_path):
    deps = _deps(tmp_path)
    payload = _payload(_call(deps, "abort", {}))
    assert payload == deps.leaf.results["abort"]
    assert deps.leaf.method_calls("abort") == [("abort", {})]


def test_abort_uses_the_short_timeout_not_the_action_one(tmp_path):
    """A stop button that waits out a 60s action budget is not a stop button."""
    from mc_agent import config
    deps = _deps(tmp_path)
    _call(deps, "abort", {})
    (_m, _p, timeout) = deps.leaf.calls[0]
    assert timeout == config.WORLD_STATE_TIMEOUT


def test_abort_takes_no_approach_label_so_it_can_never_be_refused(tmp_path):
    """The stop button must never be gated behind the failure index."""
    tool = next(t for t in mcp_server._TOOL_DEFINITIONS if t.name == "abort")
    assert "approach" not in tool.input_schema.get("properties", {})
    # Even with everything hard-blocked, abort reaches the leaf.
    deps = _deps(tmp_path)
    _hard_block(deps)
    payload = _payload(_call(deps, "abort", {}))
    assert payload == deps.leaf.results["abort"]


# ---------------------------------------------------------------------------
# Concurrency: a slow tool call must not freeze the whole event loop
# ---------------------------------------------------------------------------

def test_a_slow_tool_call_does_not_block_a_concurrent_one(tmp_path):
    """Finding: on_call_tool used to run _dispatch synchronously, so one 60s
    move_to froze the asyncio loop — no get_status, no tools/list, and no way
    for Hermes to abort its own action. Dispatch now runs in a worker thread;
    this proves two tools/call requests genuinely overlap: the fast one
    (abort — the 'hermes stop' path) completes while the slow one is still
    blocked inside its leaf call."""
    slow_started = threading.Event()
    release = threading.Event()

    class BlockingLeaf(FakeLeaf):
        def call(self, method, params, timeout=10.0):
            if method == "move_to":
                slow_started.set()
                assert release.wait(timeout=10), "slow call was never released"
            return super().call(method, params, timeout)

    deps = _deps(tmp_path, leaf=BlockingLeaf())
    server = mcp_server.build_server(deps)
    entry = server.get_request_handler("tools/call")

    async def scenario():
        slow = asyncio.create_task(entry.handler(
            _fake_ctx("tools/call"),
            CallToolRequestParams(name="move_to",
                                  arguments={"x": 1, "y": 64, "z": 1}),
        ))
        # Wait (off the loop) until move_to is provably blocked mid-leaf-call.
        assert await asyncio.to_thread(slow_started.wait, 10)
        fast = await entry.handler(
            _fake_ctx("tools/call"), CallToolRequestParams(name="abort", arguments={}))
        assert not slow.done(), "the calls serialised: the loop was blocked"
        release.set()
        return fast, await slow

    fast, slow_result = asyncio.run(scenario())
    assert _payload(fast) == deps.leaf.results["abort"]
    assert _payload(slow_result) == deps.leaf.results["move_to"]


# ---------------------------------------------------------------------------
# Failure index tools
# ---------------------------------------------------------------------------

def test_record_failure_writes_a_row_and_reports_the_count(tmp_path):
    deps = _deps(tmp_path)
    payload = _payload(_call(deps, "record_failure", {
        "goal": "get wood",
        "approach": "mine east block for wood",
        "cause": "mine reported success but no log entered inventory",
        "evidence": {"inventory_delta": 0},
    }))
    assert payload["recorded"] is True
    assert payload["times_seen"] == 1
    assert payload["hard_blocked"] is False
    row = deps.conn.execute("SELECT * FROM failures").fetchone()
    assert row["goal_signature"] == "get_wood"
    assert row["approach_signature"] == "mine_east_block_for_wood"


def test_record_failure_evidence_is_optional(tmp_path):
    deps = _deps(tmp_path)
    payload = _payload(_call(deps, "record_failure", {
        "goal": "get wood", "approach": "punch bedrock", "cause": "impossible",
    }))
    assert payload["recorded"] is True


def test_explain_failure_reports_why_and_how_many_times(tmp_path):
    deps = _deps(tmp_path)
    for _ in range(2):
        _call(deps, "record_failure", {
            "goal": "get iron gear", "approach": "mine at spawn y11",
            "cause": "died to lava",
        })
    payload = _payload(_call(deps, "explain_failure", {
        "goal": "get iron gear", "approach": "mine at spawn y11",
    }))
    assert payload["times_seen"] == 2
    assert payload["hard_blocked"] is False
    assert "died to lava" in payload["causes"]


def test_is_blocked_flips_at_the_threshold(tmp_path):
    deps = _deps(tmp_path)
    args = {"goal": "get iron gear", "approach": "mine at spawn y11"}
    for i in range(HARD_BLOCK_THRESHOLD):
        assert _payload(_call(deps, "is_blocked", args))["blocked"] is (False if i < HARD_BLOCK_THRESHOLD else True)
        _call(deps, "record_failure", {**args, "cause": "died to lava"})
    payload = _payload(_call(deps, "is_blocked", args))
    assert payload["blocked"] is True
    assert payload["times_seen"] == HARD_BLOCK_THRESHOLD


# ---------------------------------------------------------------------------
# The structural hard block on actuators
# ---------------------------------------------------------------------------

def _hard_block(deps, goal="get wood", approach="mine east block for wood"):
    for _ in range(HARD_BLOCK_THRESHOLD):
        result = _call(deps, "record_failure", {
            "goal": goal, "approach": approach, "cause": "no log entered inventory",
        })
        assert result.is_error is not True


ACTUATOR_ARGS = {
    "move_to": {"x": 1, "y": 64, "z": 1},
    "mine": {"x": 1, "y": 64, "z": 1},
    "place": {"x": 1, "y": 64, "z": 1, "item": "dirt"},
    "craft": {"item": "oak_planks", "count": 4},
    "eat": {},
}


@pytest.mark.parametrize("tool", ACTUATORS)
def test_every_actuator_refuses_a_hard_blocked_approach(tmp_path, tool):
    deps = _deps(tmp_path)
    _hard_block(deps, approach="mine east block for wood")
    before = len(deps.leaf.method_calls(tool))

    result = _call(deps, tool, {**ACTUATOR_ARGS[tool], "approach": "mine east block for wood"})

    payload = _payload(result)  # a refusal is a structured answer, not a transport error
    assert payload["executed"] is False
    assert payload["blocked"] is True
    # It names the prior failures so Hermes can relay WHY.
    assert payload["prior_failures"]
    assert payload["prior_failures"][0]["cause"] == "no log entered inventory"
    assert payload["prior_failures"][0]["times_seen"] >= HARD_BLOCK_THRESHOLD
    # And crucially: the leaf was never called.
    assert len(deps.leaf.method_calls(tool)) == before


def test_a_blocked_approach_under_threshold_still_executes(tmp_path):
    deps = _deps(tmp_path)
    _call(deps, "record_failure", {
        "goal": "get wood", "approach": "mine east block for wood", "cause": "once",
    })
    payload = _payload(_call(deps, "move_to",
                             {"x": 1, "y": 64, "z": 1, "approach": "mine east block for wood"}))
    assert payload == deps.leaf.results["move_to"]  # advisory only below the threshold


def test_an_unlabeled_call_is_never_blocked(tmp_path):
    """The documented limitation: the guarantee is label-dependent. An agent
    that never labels its approach cannot be structurally blocked."""
    deps = _deps(tmp_path)
    _hard_block(deps)
    payload = _payload(_call(deps, "move_to", {"x": 1, "y": 64, "z": 1}))
    assert payload == deps.leaf.results["move_to"]


def test_the_block_matches_semantically_equivalent_labels_via_normalization(tmp_path):
    """Labels go through the same LLM slug normalization as record_failure, so
    'Mine East Block For Wood' and 'mine east block for wood' are one approach."""
    deps = _deps(tmp_path)
    _hard_block(deps, approach="mine east block for wood")
    result = _call(deps, "move_to",
                   {"x": 1, "y": 64, "z": 1, "approach": "Mine East Block For Wood"})
    assert _payload(result)["blocked"] is True


def test_a_dead_gateway_fails_a_labeled_call_closed_with_a_readable_error(tmp_path):
    """If the approach label cannot be normalized (LLM gateway down), the call
    is refused with a readable error rather than silently skipping the check."""
    deps = _deps(tmp_path)

    class DeadOmniRoute:
        def chat(self, messages, model="auto"):
            from mc_agent.omniroute_client import OmniRouteCallFailed
            raise OmniRouteCallFailed("OmniRoute chat call failed after retry: connection refused")

    deps.omniroute = DeadOmniRoute()
    result = _call(deps, "move_to", {"x": 1, "y": 64, "z": 1, "approach": "anything"})
    assert result.is_error is True
    assert "connection refused" in result.content[0].text
    assert deps.leaf.method_calls("move_to") == []


# ---------------------------------------------------------------------------
# Structured errors: Hermes always gets something readable, never an exception
# ---------------------------------------------------------------------------

def test_unknown_tool_name_returns_structured_error_not_an_exception(tmp_path):
    result = _call(_deps(tmp_path), "fly_to_the_moon", {})
    assert result.is_error is True
    text = result.content[0].text
    assert "fly_to_the_moon" in text
    assert "move_to" in text  # names the tools that DO exist


def test_bad_arguments_return_structured_error_not_a_typeerror(tmp_path):
    result = _call(_deps(tmp_path), "move_to", {"x": 1, "y": 64, "z": 1, "nonsense": True})
    assert result.is_error is True
    assert "invalid arguments" in result.content[0].text


def test_a_dead_leaf_becomes_a_structured_error(tmp_path):
    leaf = FakeLeaf()
    leaf.raise_error = LeafError("leaf down, retrying in 4.0s (after 3 consecutive failures)")
    result = _call(_deps(tmp_path, leaf=leaf), "move_to", {"x": 1, "y": 64, "z": 1})
    assert result.is_error is True
    assert "leaf down" in result.content[0].text


# ---------------------------------------------------------------------------
# Schema honesty: what tools/list declares is exactly what dispatch accepts
# ---------------------------------------------------------------------------

SAMPLE_VALUES = {
    "x": 1, "y": 64, "z": 1,
    "item": "dirt", "count": 1,
    "approach": "some fresh approach",
    "names": ["oak_log"], "radius": 16,
    "goal": "get wood", "cause": "test", "evidence": {"k": "v"},
}


def test_every_declared_property_is_accepted_by_dispatch(tmp_path):
    deps = _deps(tmp_path)
    for tool in mcp_server._TOOL_DEFINITIONS:
        arguments = {
            name: SAMPLE_VALUES[name] for name in tool.input_schema.get("properties", {})
        }
        result = _call(deps, tool.name, arguments)
        assert result.is_error is not True, (
            f"{tool.name} rejected its own declared arguments {arguments}: "
            f"{result.content[0].text}"
        )


def test_required_lists_only_declare_declared_properties():
    for tool in mcp_server._TOOL_DEFINITIONS:
        props = set(tool.input_schema.get("properties", {}))
        assert set(tool.input_schema.get("required", [])) <= props, tool.name
