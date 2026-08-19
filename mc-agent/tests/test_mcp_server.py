import asyncio
import json

from mc_agent.director import Director
from mc_agent.memory.db import get_connection, run_migrations
from mc_agent.memory.skills import promote_skill
from mc_agent.omniroute_client import OmniRouteCallFailed
from mc_agent import mcp_server
from mcp.server.context import ServerRequestContext
from mcp.types import CallToolRequestParams, PaginatedRequestParams


class FakeOmniRoute:
    def chat(self, messages, model="auto"):
        content = messages[-1]["content"]
        if content.startswith("Reduce the following"):
            text = content.rsplit("\n\n", 1)[-1]
            return text.strip().lower().replace(" ", "_")[:40]
        # Any planning prompt: finish immediately so background goal threads
        # terminate deterministically during these tests.
        return '{"action": "done", "params": {"success": true, "summary": "ok"}}'


class FakeLeaf:
    def call(self, method, params, timeout=10.0):
        return {"ok": True}


def _director(tmp_path):
    conn = get_connection(tmp_path / "test.db")
    run_migrations(conn)
    return Director(leaf_client=FakeLeaf(), conn=conn, omniroute=FakeOmniRoute())


def test_set_goal_tool_matches_director(tmp_path):
    director = _director(tmp_path)
    result = mcp_server.set_goal(director, goal="get wood")
    assert result["accepted"] is True
    assert "goal_id" in result


def test_get_status_tool(tmp_path):
    director = _director(tmp_path)
    result = mcp_server.get_status(director)
    assert result["state"] == "idle"


def test_stop_tool(tmp_path):
    director = _director(tmp_path)
    goal = mcp_server.set_goal(director, goal="get wood")
    result = mcp_server.stop(director, goal_id=goal["goal_id"])
    assert result["stopped"] is True


def test_list_skills_tool_returns_promoted_skills(tmp_path):
    director = _director(tmp_path)
    promote_skill(director._conn, name="mine_iron", preconditions={}, code="x")
    result = mcp_server.list_skills_tool(director)
    assert any(s["name"] == "mine_iron" for s in result)


def test_list_skills_tool_returns_only_the_spec_contract_fields(tmp_path):
    """Spec Section 5: list_skills() -> [{name, verified_count, preconditions, last_used_at}].

    The raw `skills` row also has `id`, `code`, `preconditions_json` and
    `avg_ticks`; leaking those means Hermes relays skill source code as chat
    text and gets `preconditions` as a JSON string instead of an object.
    """
    director = _director(tmp_path)
    promote_skill(
        director._conn,
        name="mine_iron",
        preconditions={"has_pickaxe": True},
        code="def run(bot): ...",
    )

    (skill,) = mcp_server.list_skills_tool(director)

    assert set(skill.keys()) == {"name", "verified_count", "preconditions", "last_used_at"}
    assert skill["preconditions"] == {"has_pickaxe": True}
    assert skill["verified_count"] == 1
    assert isinstance(skill["last_used_at"], float)


def test_explain_failure_tool_shape(tmp_path):
    director = _director(tmp_path)
    result = mcp_server.explain_failure_tool(director, goal_or_approach="get iron gear")
    assert set(result.keys()) == {"times_seen", "hard_blocked", "causes"}


def _fake_ctx(method: str) -> ServerRequestContext:
    # Handlers built by `build_server` never touch `ctx`, so a bare stand-in
    # for the required (non-Optional) dataclass fields is enough here.
    return ServerRequestContext(
        session=None,
        lifespan_context={},
        protocol_version="2026-06-18",
        method=method,
    )


def test_build_server_registers_six_tools(tmp_path):
    director = _director(tmp_path)
    server = mcp_server.build_server(director)

    list_entry = server.get_request_handler("tools/list")
    assert list_entry is not None
    result = asyncio.run(list_entry.handler(_fake_ctx("tools/list"), PaginatedRequestParams()))
    names = {tool.name for tool in result.tools}
    assert names == {
        "set_goal",
        "get_status",
        "stop",
        "query_memory",
        "list_skills",
        "explain_failure",
    }


def test_build_server_dispatches_call_tool_by_name(tmp_path):
    director = _director(tmp_path)
    server = mcp_server.build_server(director)

    call_entry = server.get_request_handler("tools/call")
    assert call_entry is not None

    result = asyncio.run(
        call_entry.handler(
            _fake_ctx("tools/call"),
            CallToolRequestParams(name="set_goal", arguments={"goal": "get wood"}),
        )
    )
    payload = json.loads(result.content[0].text)
    assert payload["accepted"] is True
    assert "goal_id" in payload


def _schema_for(tool_name: str) -> dict:
    (tool,) = [t for t in mcp_server._TOOL_DEFINITIONS if t.name == tool_name]
    return tool.input_schema


def test_declared_schemas_cover_every_optional_parameter():
    """A client that builds calls from `tools/list` can only use what the schema declares.

    Dispatch happens via `**arguments`, so an undeclared-but-accepted parameter
    still *works* if a caller guesses it -- which is exactly why this gap was
    invisible: `priority`, `override`, `goal_id` and `reason` were accepted by
    the functions but discoverable nowhere. Assert the declared properties match
    the real signatures, and that none of the optional ones are marked required.
    """
    set_goal_schema = _schema_for("set_goal")
    assert set(set_goal_schema["properties"]) >= {"goal", "priority", "override"}
    assert set_goal_schema["properties"]["priority"]["type"] == "string"
    assert set_goal_schema["properties"]["priority"]["default"] == "normal"
    assert set_goal_schema["properties"]["override"]["type"] == "boolean"
    assert set_goal_schema["properties"]["override"]["default"] is False
    assert set_goal_schema["required"] == ["goal"]

    get_status_schema = _schema_for("get_status")
    assert set(get_status_schema["properties"]) >= {"goal_id"}
    assert get_status_schema["properties"]["goal_id"]["type"] == "string"
    assert get_status_schema.get("required", []) == []

    stop_schema = _schema_for("stop")
    assert set(stop_schema["properties"]) >= {"goal_id", "reason"}
    assert stop_schema["properties"]["goal_id"]["type"] == "string"
    assert stop_schema["properties"]["reason"]["type"] == "string"
    assert stop_schema.get("required", []) == []


def test_every_declared_property_is_accepted_by_dispatch(tmp_path):
    """Cross-check the schemas against reality: everything declared must dispatch.

    Guards the other direction from the test above -- a schema that declares a
    parameter the function doesn't accept would produce a TypeError for any
    client that trusted it.
    """
    director = _director(tmp_path)
    server = mcp_server.build_server(director)
    call_entry = server.get_request_handler("tools/call")

    sample_values = {
        "goal": "get wood",
        "approach_hint": "chop the nearest tree",
        "priority": "urgent",
        "override": True,
        "goal_id": "no-such-goal",
        "reason": "user asked",
        "question": "wood",
        "goal_or_approach": "get iron gear",
    }

    for tool in mcp_server._TOOL_DEFINITIONS:
        arguments = {
            name: sample_values[name] for name in tool.input_schema.get("properties", {})
        }
        result = asyncio.run(
            call_entry.handler(
                _fake_ctx("tools/call"),
                CallToolRequestParams(name=tool.name, arguments=arguments),
            )
        )
        assert result.is_error is False, (
            f"{tool.name} rejected its own declared arguments {arguments}: "
            f"{result.content[0].text}"
        )


def test_unknown_tool_name_returns_structured_error_not_an_exception(tmp_path):
    """Spec Section 5: tools return structured reason strings on error, never raise."""
    director = _director(tmp_path)
    server = mcp_server.build_server(director)
    call_entry = server.get_request_handler("tools/call")

    result = asyncio.run(
        call_entry.handler(
            _fake_ctx("tools/call"),
            CallToolRequestParams(name="fly_to_the_moon", arguments={}),
        )
    )

    assert result.is_error is True
    text = result.content[0].text
    assert "fly_to_the_moon" in text
    # Relayable as a sentence: it names the tools that DO exist rather than
    # dumping a traceback.
    assert "set_goal" in text


def test_bad_arguments_return_structured_error_not_a_typeerror(tmp_path):
    director = _director(tmp_path)
    server = mcp_server.build_server(director)
    call_entry = server.get_request_handler("tools/call")

    result = asyncio.run(
        call_entry.handler(
            _fake_ctx("tools/call"),
            CallToolRequestParams(name="set_goal", arguments={"goal": "x", "nonsense": 1}),
        )
    )

    assert result.is_error is True
    assert "invalid arguments" in result.content[0].text


def test_downstream_exception_becomes_structured_error(tmp_path):
    """A dead OmniRoute gateway must not propagate as a raw stack trace.

    `_normalize_goal` calls OmniRoute on every set_goal, so an
    OmniRouteCallFailed from a down gateway is the realistic version of this.
    """
    conn = get_connection(tmp_path / "test.db")
    run_migrations(conn)

    class DeadOmniRoute:
        def chat(self, messages, model="auto"):
            raise OmniRouteCallFailed("OmniRoute chat call failed after retry: connection refused")

    director = Director(leaf_client=FakeLeaf(), conn=conn, omniroute=DeadOmniRoute())
    server = mcp_server.build_server(director)
    call_entry = server.get_request_handler("tools/call")

    result = asyncio.run(
        call_entry.handler(
            _fake_ctx("tools/call"),
            CallToolRequestParams(name="set_goal", arguments={"goal": "get wood"}),
        )
    )

    assert result.is_error is True
    text = result.content[0].text
    assert "set_goal" in text
    assert "connection refused" in text


# ---------------------------------------------------------------------------
# approach_hint: the hard-block gate must be reachable through the MCP surface
# ---------------------------------------------------------------------------

def test_set_goal_schema_exposes_approach_hint():
    """A client building calls from tools/list can only pass what the schema
    declares; without this, the hard-block gate depended on a parameter no
    caller could discover."""
    schema = _schema_for("set_goal")
    assert "approach_hint" in schema["properties"]
    assert schema["properties"]["approach_hint"]["type"] == "string"
    assert "approach_hint" not in schema.get("required", [])


def test_hard_blocked_approach_is_refused_through_the_mcp_entry_point(tmp_path):
    from mc_agent.memory.failures import record_failure, HARD_BLOCK_THRESHOLD

    director = _director(tmp_path)
    goal_sig = director._normalize_goal("get iron gear")
    for _ in range(HARD_BLOCK_THRESHOLD):
        record_failure(director._conn, goal_sig, "mine_at_spawn_y11",
                       cause="died to lava", evidence={})

    server = mcp_server.build_server(director)
    call_entry = server.get_request_handler("tools/call")
    result = asyncio.run(
        call_entry.handler(
            _fake_ctx("tools/call"),
            CallToolRequestParams(name="set_goal", arguments={
                "goal": "get iron gear",
                "approach_hint": "mine at spawn y11",
            }),
        )
    )

    assert result.is_error is False  # a refusal is a structured answer, not an error
    payload = json.loads(result.content[0].text)
    assert payload["accepted"] is False
    assert "blocked" in payload["reason"].lower()


# ---------------------------------------------------------------------------
# query_memory: real search over episodes AND facts
# ---------------------------------------------------------------------------

def test_query_memory_finds_episodes_by_keyword_not_whole_question(tmp_path):
    from mc_agent.memory.episodes import create_episode

    director = _director(tmp_path)
    create_episode(director._conn, goal="get iron gear from the mountain", plan_json="[]")

    # The old LIKE %<entire question>% match would find nothing for this
    # phrasing; keyword search must.
    result = mcp_server.query_memory(director, question="what happened with iron?")
    assert any("iron" in e["goal"] for e in result["episodes"])


def test_query_memory_returns_real_facts_not_hardcoded_empty(tmp_path):
    from mc_agent.memory.facts import upsert_fact

    director = _director(tmp_path)
    upsert_fact(director._conn, kind="resource_location", key="iron_ore@5,12,5",
                value={"block": "iron_ore"})

    result = mcp_server.query_memory(director, question="where did we see iron ore?")
    assert result["facts"], "facts must come from the real store"
    assert "iron_ore" in result["facts"][0]["key"]


def test_query_memory_with_no_matches_returns_empty_lists(tmp_path):
    director = _director(tmp_path)
    result = mcp_server.query_memory(director, question="zzz unmatched nonsense")
    assert result == {"facts": [], "episodes": []}


def test_stop_schema_describes_the_actual_default_behavior():
    """Review issue 8 (docs): director.stop(None) stops the ACTIVE goal; the
    schema used to say "omit to stop nothing", which would teach Hermes the
    opposite of what the tool does."""
    from mc_agent.mcp_server import _TOOL_DEFINITIONS

    stop_tool = next(t for t in _TOOL_DEFINITIONS if t.name == "stop")
    description = stop_tool.input_schema["properties"]["goal_id"]["description"]
    assert "active" in description.lower()
    assert "stop nothing" not in description.lower()
