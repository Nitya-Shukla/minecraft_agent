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

from mc_agent.memory.db import search as _search
from mc_agent.memory.skills import list_skills as _list_skills
from mc_agent.memory.failures import explain_failure as _explain_failure


def set_goal(director, goal: str, priority: str = "normal", override: bool = False,
             approach_hint: str | None = None) -> dict:
    return director.set_goal(goal, priority=priority, override=override,
                             approach_hint=approach_hint)


def get_status(director, goal_id: str | None = None) -> dict:
    return director.get_status(goal_id)


def stop(director, goal_id: str | None = None, reason: str | None = None) -> dict:
    return director.stop(goal_id, reason)


def query_memory(director, question: str) -> dict:
    # Keyword search over episodes AND facts (memory.db.search): a natural-
    # language question matches on its keywords, ranked by how many hit —
    # not on the whole sentence appearing verbatim in a goal.
    result = _search(director._conn, question, limit=10)
    return {"facts": result["facts"], "episodes": result["episodes"]}


def list_skills_tool(director) -> list[dict]:
    # The spec (Section 5) contract for this tool is
    # [{name, verified_count, preconditions, last_used_at}] -- deliberately NOT
    # the raw `skills` row, which also carries `code` (potentially large,
    # useless to Hermes as chat text) and `preconditions_json` (a JSON string
    # where the contract asks for a real object). Trim and re-parse here so the
    # tool surface matches the documented shape.
    trimmed = []
    for row in _list_skills(director._conn):
        raw_preconditions = row.get("preconditions_json")
        try:
            preconditions = json.loads(raw_preconditions) if raw_preconditions else {}
        except (TypeError, ValueError):
            preconditions = {}
        trimmed.append({
            "name": row["name"],
            "verified_count": row["verified_count"],
            "preconditions": preconditions,
            "last_used_at": row["last_used_at"],
        })
    return trimmed


def explain_failure_tool(director, goal_or_approach: str) -> dict:
    goal_sig = director._normalize_goal(goal_or_approach)
    return _explain_failure(director._conn, goal_sig)


# Every parameter the corresponding function above actually accepts must be
# declared here: a client building calls purely from `tools/list`'s schema (which
# is the whole point of the schema) can only discover what this list says. An
# optional parameter that is omitted here is effectively invisible/inert to such
# a client even though dispatch would happily pass it through **arguments.
_TOOL_DEFINITIONS = [
    Tool(name="set_goal", description="Start a Minecraft goal", inputSchema={
        "type": "object",
        "properties": {
            "goal": {"type": "string", "description": "Natural-language goal, e.g. 'get wood'"},
            "priority": {
                "type": "string",
                "enum": ["normal", "urgent"],
                "default": "normal",
                "description": (
                    "'normal' is refused while another goal is running; "
                    "'urgent' preempts (aborts) the running goal and starts "
                    "immediately."
                ),
            },
            "override": {
                "type": "boolean",
                "default": False,
                "description": "Force a hard-blocked approach (>=3 recorded failures) to be attempted anyway.",
            },
            "approach_hint": {
                "type": "string",
                "description": (
                    "Optional: the approach you want tried, e.g. 'mine at spawn "
                    "y11'. Checked against the failure index up front — a "
                    "hard-blocked approach (3+ recorded failures) is refused "
                    "with accepted=false unless override=true. The planner's "
                    "own chosen approaches are checked during execution "
                    "regardless of whether a hint is given."
                ),
            },
        },
        "required": ["goal"]}),
    Tool(name="get_status", description="Check current bot status", inputSchema={
        "type": "object",
        "properties": {
            "goal_id": {
                "type": "string",
                "description": "Goal to report on; omit for overall/idle status.",
            },
        }}),
    Tool(name="stop", description="Stop the current goal", inputSchema={
        "type": "object",
        "properties": {
            "goal_id": {"type": "string", "description": "Goal to stop; omit to stop the currently active goal."},
            "reason": {"type": "string", "description": "Human-readable reason, recorded on the episode."},
        }}),
    Tool(name="query_memory", description="Search past episodes and facts", inputSchema={
        "type": "object", "properties": {"question": {"type": "string"}}, "required": ["question"]}),
    Tool(name="list_skills", description="List learned skills", inputSchema={"type": "object", "properties": {}}),
    Tool(name="explain_failure", description="Explain why a goal/approach has failed before", inputSchema={
        "type": "object", "properties": {"goal_or_approach": {"type": "string"}}, "required": ["goal_or_approach"]}),
]


class UnknownToolError(Exception):
    """Raised by dispatch for a tool name this server does not expose."""


def _error_text(tool_name: str, exc: Exception) -> str:
    """Turn an exception into one relayable sentence.

    Hermes reads tool output back to a human in chat, so the text has to name
    the tool and say what went wrong in prose. `TypeError` from `**arguments`
    is called out separately because its message ("unexpected keyword argument
    'goa'") is meaningless without the "you passed the wrong arguments" framing.
    """
    if isinstance(exc, UnknownToolError):
        return str(exc)
    if isinstance(exc, TypeError):
        return f"Tool '{tool_name}' was called with invalid arguments: {exc}"
    detail = str(exc) or exc.__class__.__name__
    return f"Tool '{tool_name}' failed: {detail}"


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
            raise UnknownToolError(
                f"Unknown tool '{name}'. mc-agent exposes: {', '.join(sorted(handlers))}."
            )
        return handlers[name]()

    async def on_list_tools(ctx, params: PaginatedRequestParams | None) -> ListToolsResult:
        return ListToolsResult(tools=_TOOL_DEFINITIONS)

    async def on_call_tool(ctx, params: CallToolRequestParams) -> CallToolResult:
        # Spec Section 5: "All tools return structured `reason`/`cause` strings on
        # error rather than raising — Hermes needs something it can relay as a
        # sentence, not a stack trace." So nothing from _dispatch is allowed to
        # propagate: an unknown tool name, bad/missing arguments (TypeError from
        # **arguments), or a downstream failure (e.g. OmniRouteCallFailed when the
        # LLM gateway is dead) all become an is_error CallToolResult carrying a
        # readable reason.
        try:
            result = _dispatch(params.name, params.arguments or {})
            text = json.dumps(result)
        except Exception as exc:  # noqa: BLE001 - deliberately broad, see comment above
            return CallToolResult(
                is_error=True,
                content=[TextContent(type="text", text=_error_text(params.name, exc))],
            )
        return CallToolResult(content=[TextContent(type="text", text=text)])

    server.add_request_handler("tools/list", PaginatedRequestParams, on_list_tools)
    server.add_request_handler("tools/call", CallToolRequestParams, on_call_tool)

    return server
