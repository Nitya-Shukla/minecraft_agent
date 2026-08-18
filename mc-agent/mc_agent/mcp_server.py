from mcp.server import Server
from mcp.types import (
    Tool,
    TextContent,
    ListToolsResult,
    CallToolResult,
    PaginatedRequestParams,
    CallToolRequestParams,
)
import json

from mc_agent.memory.skills import list_skills as _list_skills
from mc_agent.memory.failures import explain_failure as _explain_failure


def set_goal(director, goal: str, priority: str = "normal", override: bool = False) -> dict:
    return director.set_goal(goal, priority=priority, override=override)


def get_status(director, goal_id: str | None = None) -> dict:
    return director.get_status(goal_id)


def stop(director, goal_id: str | None = None, reason: str | None = None) -> dict:
    return director.stop(goal_id, reason)


def query_memory(director, question: str) -> dict:
    rows = director._conn.execute(
        "SELECT * FROM episodes WHERE goal LIKE ? LIMIT 10", (f"%{question}%",)
    ).fetchall()
    return {"facts": [], "episodes": [dict(r) for r in rows]}


def list_skills_tool(director) -> list[dict]:
    return _list_skills(director._conn)


def explain_failure_tool(director, goal_or_approach: str) -> dict:
    goal_sig = director._normalize_goal(goal_or_approach)
    return _explain_failure(director._conn, goal_sig)


_TOOL_DEFINITIONS = [
    Tool(name="set_goal", description="Start a Minecraft goal", inputSchema={
        "type": "object", "properties": {"goal": {"type": "string"}}, "required": ["goal"]}),
    Tool(name="get_status", description="Check current bot status", inputSchema={"type": "object", "properties": {}}),
    Tool(name="stop", description="Stop the current goal", inputSchema={"type": "object", "properties": {}}),
    Tool(name="query_memory", description="Search past episodes and facts", inputSchema={
        "type": "object", "properties": {"question": {"type": "string"}}, "required": ["question"]}),
    Tool(name="list_skills", description="List learned skills", inputSchema={"type": "object", "properties": {}}),
    Tool(name="explain_failure", description="Explain why a goal/approach has failed before", inputSchema={
        "type": "object", "properties": {"goal_or_approach": {"type": "string"}}, "required": ["goal_or_approach"]}),
]


def build_server(director) -> Server:
    """Build the mc-agent MCP server.

    The installed `mcp` SDK (2.0.0) replaced the older decorator-based
    `@server.list_tools()` / `@server.call_tool()` registration API with a
    generic, method-name-keyed `Server.add_request_handler(method,
    params_type, handler)` mechanism (see `mcp.server.lowlevel.server.Server`).
    Handlers are registered against the JSON-RPC method names `"tools/list"`
    and `"tools/call"`, each taking `(ctx, params)` and returning the
    corresponding `mcp.types` result model.
    """
    server = Server("mc-agent")

    def _dispatch(name: str, arguments: dict) -> dict | list[dict]:
        handlers = {
            "set_goal": lambda: set_goal(director, **arguments),
            "get_status": lambda: get_status(director, **arguments),
            "stop": lambda: stop(director, **arguments),
            "query_memory": lambda: query_memory(director, **arguments),
            "list_skills": lambda: list_skills_tool(director),
            "explain_failure": lambda: explain_failure_tool(director, **arguments),
        }
        if name not in handlers:
            raise ValueError(f"Unknown tool: {name}")
        return handlers[name]()

    async def on_list_tools(ctx, params: PaginatedRequestParams | None) -> ListToolsResult:
        return ListToolsResult(tools=_TOOL_DEFINITIONS)

    async def on_call_tool(ctx, params: CallToolRequestParams) -> CallToolResult:
        result = _dispatch(params.name, params.arguments or {})
        return CallToolResult(content=[TextContent(type="text", text=json.dumps(result))])

    server.add_request_handler("tools/list", PaginatedRequestParams, on_list_tools)
    server.add_request_handler("tools/call", CallToolRequestParams, on_call_tool)

    return server
