import asyncio
import json

from mc_agent.director import Director
from mc_agent.memory.db import get_connection, run_migrations
from mc_agent.memory.skills import promote_skill
from mc_agent import mcp_server
from mcp.server.context import ServerRequestContext
from mcp.types import CallToolRequestParams, PaginatedRequestParams


class FakeOmniRoute:
    def chat(self, messages, model="auto"):
        return messages[-1]["content"].strip().lower().replace(" ", "_")[:40]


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
