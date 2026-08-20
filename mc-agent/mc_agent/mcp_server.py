"""The mc-agent MCP tool surface: fine-grained tools for a tool-calling agent.

Hermes is the agent — planning, memory, skills, and conversation all live
there. This server exposes only what Hermes cannot do itself:

  * actuators/perception: thin pass-throughs to the mc-leaf Mineflayer
    executor, returning the leaf's honest result verbatim;
  * get_status: hp/hunger/position plus what the in-process Reflex safety
    layer did recently (it runs at 10 Hz with no LLM — a creeper fuse is
    1.5 s, far inside any chat round-trip);
  * the failure index: record_failure / explain_failure / is_blocked, plus a
    STRUCTURAL hard block — an actuator call labeled with an `approach` that
    has 3+ recorded failures is refused with the prior failures named,
    instead of executing.

The structural guarantee is LABEL-DEPENDENT and documented as such in every
actuator's schema: an agent that never labels its approach cannot be blocked.
We do not pretend otherwise.

Error contract (spec section 6): every tool returns something Hermes can
relay as a sentence. Unknown tools, bad arguments (TypeError from
**arguments), and downstream failures (dead leaf, dead LLM gateway) become an
is_error CallToolResult with readable text — never a raw exception. A
hard-block refusal is NOT an error: it is a structured answer
({executed: false, blocked: true, prior_failures: [...]}).
"""

import asyncio
import json
from dataclasses import dataclass
from sqlite3 import Connection

from mcp.server import Server
from mcp.types import (
    Tool,
    TextContent,
    ListToolsResult,
    CallToolResult,
    PaginatedRequestParams,
    CallToolRequestParams,
)

from mc_agent import config
from mc_agent.memory import failures as failure_index
from mc_agent.memory.failures import HARD_BLOCK_THRESHOLD
from mc_agent.memory.signature import normalize_approach, normalize_goal


@dataclass
class ToolDeps:
    """Everything the tool surface needs, wired by __main__.py.

    omniroute exists ONLY for signature normalization in the failure index
    (goal/approach text -> stable slug); no other tool calls an LLM.
    reflex_log is the ReflexEventLog the ReflexRunner writes into.
    """
    leaf: object
    conn: Connection
    omniroute: object
    reflex_log: object | None = None


# ---------------------------------------------------------------------------
# The structural hard block
# ---------------------------------------------------------------------------

def _approach_refusal(deps: ToolDeps, approach: str | None) -> dict | None:
    """Refusal payload when `approach` is labeled and hard-blocked, else None.

    The label goes through the same LLM slug normalization as record_failure,
    so semantically-equivalent phrasings match one signature. Blocked under
    ANY goal means refused: the actuator carries no goal context (the goal
    lives in Hermes), and an approach that killed the bot three times is
    worth refusing regardless of what it is currently in service of.

    Fails CLOSED: if normalization itself fails (LLM gateway down), the
    exception propagates and the MCP layer turns it into a readable is_error
    result — a labeled call is never silently executed unchecked.
    """
    if approach is None:
        return None
    sig = normalize_approach(deps.omniroute, approach, conn=deps.conn)
    blocked_rows = [
        r for r in failure_index.lookup_approach_blockers(deps.conn, sig)
        if r["times_seen"] >= HARD_BLOCK_THRESHOLD
    ]
    if not blocked_rows:
        return None
    total = sum(r["times_seen"] for r in blocked_rows)
    return {
        "executed": False,
        "blocked": True,
        "approach": approach,
        "approach_signature": sig,
        "reason": (
            f"approach '{approach}' is hard-blocked: it has "
            f"{total} recorded failures (threshold {HARD_BLOCK_THRESHOLD}). "
            "Pick a different approach, or interrogate the record with "
            "explain_failure."
        ),
        "prior_failures": [
            {
                "goal_signature": r["goal_signature"],
                "cause": r["cause"],
                "times_seen": r["times_seen"],
                "last_occurred_at": r["occurred_at"],
            }
            for r in blocked_rows
        ],
    }


# ---------------------------------------------------------------------------
# Actuators: thin pass-throughs, leaf result returned verbatim
# ---------------------------------------------------------------------------

def _actuate(deps: ToolDeps, method: str, params: dict, approach: str | None) -> dict:
    refusal = _approach_refusal(deps, approach)
    if refusal is not None:
        return refusal
    return deps.leaf.call(method, params, timeout=config.LEAF_ACTION_TIMEOUT)


def move_to(deps, x: float, y: float, z: float, approach: str | None = None) -> dict:
    return _actuate(deps, "move_to", {"x": x, "y": y, "z": z}, approach)


def mine(deps, x: float, y: float, z: float, approach: str | None = None) -> dict:
    return _actuate(deps, "mine", {"x": x, "y": y, "z": z}, approach)


def place(deps, x: float, y: float, z: float, item: str, approach: str | None = None) -> dict:
    return _actuate(deps, "place", {"x": x, "y": y, "z": z, "item": item}, approach)


def craft(deps, item: str, count: int, approach: str | None = None) -> dict:
    return _actuate(deps, "craft", {"item": item, "count": count}, approach)


def eat(deps, approach: str | None = None) -> dict:
    return _actuate(deps, "eat", {}, approach)


def abort(deps) -> dict:
    """The stop button: cancel whatever the leaf is doing right now (an
    in-flight move_to/mine resolves promptly with aborted:true). Deliberately
    NOT an _actuate pass-through: it takes no approach label and is never
    gated on the failure index — a stop button that can be refused is not a
    stop button. Uses the short timeout for the same reason."""
    return deps.leaf.call("abort", {}, timeout=config.WORLD_STATE_TIMEOUT)


# ---------------------------------------------------------------------------
# Perception
# ---------------------------------------------------------------------------

def get_world_state(deps) -> dict:
    """The leaf's full payload, verbatim — position, health, food, air,
    physics, inventory, nearby_entities, nearby_hostiles, notable_blocks."""
    return deps.leaf.call("get_world_state", {}, timeout=config.WORLD_STATE_TIMEOUT)


def find_blocks(deps, names, radius: float | None = None, count: int | None = None) -> dict:
    """Pass-through to the leaf's find_blocks. Absent optionals are OMITTED
    from the wire so the leaf's own defaults (radius 32 clamped to 64,
    count 16) apply — this layer does not re-implement or reshape them."""
    params: dict = {"names": names}
    if radius is not None:
        params["radius"] = radius
    if count is not None:
        params["count"] = count
    return deps.leaf.call("find_blocks", params, timeout=config.WORLD_STATE_TIMEOUT)


# ---------------------------------------------------------------------------
# Safety/state
# ---------------------------------------------------------------------------

def get_status(deps) -> dict:
    """Slim status: hp, hunger, position, and the recent reflex events (what
    the safety layer did while Hermes wasn't looking). No goal/episode state —
    there are no goals here any more. Degrades to "unknown" on a dead leaf;
    a status poll must never fail because the bot is disconnected."""
    status: dict = {"hp": "unknown", "hunger": "unknown", "position": "unknown"}
    try:
        world = deps.leaf.call("get_world_state", {}, timeout=config.WORLD_STATE_TIMEOUT)
    except Exception:
        world = None
    if isinstance(world, dict):
        status["hp"] = world.get("health", "unknown")
        status["hunger"] = world.get("food", "unknown")
        status["position"] = world.get("position", "unknown")
    status["reflex_events"] = (
        deps.reflex_log.recent(5) if deps.reflex_log is not None else []
    )
    return status


# ---------------------------------------------------------------------------
# Failure index
# ---------------------------------------------------------------------------

def record_failure(deps, goal: str, approach: str, cause: str,
                   evidence: dict | None = None) -> dict:
    goal_sig = normalize_goal(deps.omniroute, goal, conn=deps.conn)
    approach_sig = normalize_approach(deps.omniroute, approach, conn=deps.conn)
    failure_index.record_failure(deps.conn, goal_sig, approach_sig, cause, evidence or {})
    summary = failure_index.explain_failure(deps.conn, goal_sig, approach_signature=approach_sig)
    return {
        "recorded": True,
        "goal_signature": goal_sig,
        "approach_signature": approach_sig,
        "times_seen": summary["times_seen"],
        "hard_blocked": summary["hard_blocked"],
    }


def explain_failure(deps, goal: str, approach: str | None = None) -> dict:
    goal_sig = normalize_goal(deps.omniroute, goal, conn=deps.conn)
    approach_sig = (normalize_approach(deps.omniroute, approach, conn=deps.conn)
                    if approach is not None else None)
    summary = failure_index.explain_failure(deps.conn, goal_sig, approach_signature=approach_sig)
    summary["goal_signature"] = goal_sig
    if approach_sig is not None:
        summary["approach_signature"] = approach_sig
    return summary


def is_blocked(deps, goal: str, approach: str) -> dict:
    goal_sig = normalize_goal(deps.omniroute, goal, conn=deps.conn)
    approach_sig = normalize_approach(deps.omniroute, approach, conn=deps.conn)
    summary = failure_index.explain_failure(deps.conn, goal_sig, approach_signature=approach_sig)
    return {
        "blocked": failure_index.is_hard_blocked(deps.conn, goal_sig, approach_sig),
        "times_seen": summary["times_seen"],
        "threshold": HARD_BLOCK_THRESHOLD,
        "goal_signature": goal_sig,
        "approach_signature": approach_sig,
    }


# ---------------------------------------------------------------------------
# Tool definitions
# ---------------------------------------------------------------------------

_APPROACH_PROPERTY = {
    "type": "string",
    "description": (
        "Optional label: the approach this action is part of, e.g. 'mine east "
        "block for wood'. If this approach has 3+ recorded failures in the "
        "failure index, the call is REFUSED (executed:false, blocked:true, "
        "with the prior failures) instead of executing. The block only fires "
        "when you label — an unlabeled call is never blocked — so label your "
        "actions when acting on a goal that has failed before."
    ),
}

_COORDS = {
    "x": {"type": "number"},
    "y": {"type": "number"},
    "z": {"type": "number"},
}

# Every parameter the corresponding function above actually accepts must be
# declared here: a client building calls purely from `tools/list`'s schema can
# only discover what this list says. An optional parameter omitted here is
# effectively invisible/inert to such a client even though dispatch would
# happily pass it through **arguments.
_TOOL_DEFINITIONS = [
    Tool(
        name="move_to",
        description=(
            "Pathfind the bot to block coordinates (x, y, z). Returns the "
            "leaf's honest result: {arrived, position, aborted} — arrived can "
            "be false (no path) and aborted true (the reflex safety layer "
            "preempted the move). Refused if the optional `approach` label is "
            "hard-blocked in the failure index."
        ),
        inputSchema={
            "type": "object",
            "properties": {**_COORDS, "approach": _APPROACH_PROPERTY},
            "required": ["x", "y", "z"],
        },
    ),
    Tool(
        name="mine",
        description=(
            "Mine the block at (x, y, z). Returns the leaf's honest result "
            "(whether the block actually broke / the drop was picked up). "
            "Refused if the optional `approach` label is hard-blocked."
        ),
        inputSchema={
            "type": "object",
            "properties": {**_COORDS, "approach": _APPROACH_PROPERTY},
            "required": ["x", "y", "z"],
        },
    ),
    Tool(
        name="place",
        description=(
            "Place `item` from inventory at (x, y, z). Returns the leaf's "
            "honest result (placed:false when the item isn't held or the spot "
            "is invalid). Refused if the optional `approach` label is "
            "hard-blocked."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                **_COORDS,
                "item": {"type": "string", "description": "Inventory item name, e.g. 'dirt'."},
                "approach": _APPROACH_PROPERTY,
            },
            "required": ["x", "y", "z", "item"],
        },
    ),
    Tool(
        name="craft",
        description=(
            "Craft `count` of `item` (uses a crafting table if one is in "
            "reach). Returns the honest inventory delta — trust that, not the "
            "requested count. Refused if the optional `approach` label is "
            "hard-blocked."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "item": {"type": "string", "description": "Item to craft, e.g. 'oak_planks'."},
                "count": {"type": "integer", "description": "How many items you want."},
                "approach": _APPROACH_PROPERTY,
            },
            "required": ["item", "count"],
        },
    ),
    Tool(
        name="eat",
        description=(
            "Eat the best food in inventory. Returns the leaf's honest "
            "{ate: bool, ...}. Refused if the optional `approach` label is "
            "hard-blocked."
        ),
        inputSchema={
            "type": "object",
            "properties": {"approach": _APPROACH_PROPERTY},
        },
    ),
    Tool(
        name="get_world_state",
        description=(
            "Full perception snapshot from the leaf, verbatim: position, "
            "health, food, air, physics (is_on_ground, velocity_y, "
            "distance_to_ground_below), inventory, nearby_entities, "
            "nearby_hostiles (nearest first), and notable_blocks (counts of "
            "interesting blocks within ~16 blocks, e.g. {\"oak_log\": 12})."
        ),
        inputSchema={"type": "object", "properties": {}},
    ),
    Tool(
        name="find_blocks",
        description=(
            "Locate blocks by name near the bot. Returns {blocks: [{name, "
            "position:{x,y,z}, distance}], unknown_names: [...]} sorted "
            "nearest first. Names not in the game's registry come back in "
            "unknown_names instead of silently matching nothing."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "names": {
                    "description": "Block name or list of names, e.g. 'oak_log' or ['oak_log', 'birch_log'].",
                    "anyOf": [
                        {"type": "string"},
                        {"type": "array", "items": {"type": "string"}},
                    ],
                },
                "radius": {"type": "number", "description": "Search radius in blocks (default 32, clamped to 64)."},
                "count": {"type": "integer", "description": "Max matches to return (default 16)."},
            },
            "required": ["names"],
        },
    ),
    Tool(
        name="abort",
        description=(
            "STOP: cancel the bot's in-flight action immediately (a running "
            "move_to or mine resolves promptly with aborted:true; that "
            "caller sees the honest partial result). Use this when the user "
            "says stop, or to preempt an action you no longer want. Returns "
            "the leaf's honest {aborted: true, was_active: bool} — "
            "was_active false means nothing was running. Never refused by "
            "the failure index."
        ),
        inputSchema={"type": "object", "properties": {}},
    ),
    Tool(
        name="get_status",
        description=(
            "Slim status check: hp, hunger, position, and reflex_events — the "
            "last few actions the in-process safety layer took on its own "
            "(fleeing hostiles, surfacing, emergency eating) while you weren't "
            "looking. All perception fields degrade to \"unknown\" when the "
            "bot is disconnected."
        ),
        inputSchema={"type": "object", "properties": {}},
    ),
    Tool(
        name="record_failure",
        description=(
            "Record that an approach to a goal failed, in mc-agent's "
            "structural failure index. After 3 recorded failures the "
            "(goal, approach) pair is HARD-BLOCKED: is_blocked reports it, and "
            "any actuator call labeled with that approach is refused. Goal and "
            "approach are normalized to stable signatures, so phrasing "
            "variants match."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "goal": {"type": "string", "description": "What you were trying to achieve, e.g. 'get wood'."},
                "approach": {"type": "string", "description": "How you were trying, e.g. 'mine east block for wood'."},
                "cause": {"type": "string", "description": "Why it failed, one honest sentence."},
                "evidence": {"type": "object", "description": "Optional structured evidence (world state, deltas)."},
            },
            "required": ["goal", "approach", "cause"],
        },
    ),
    Tool(
        name="explain_failure",
        description=(
            "Why a goal (optionally narrowed to one approach) is discouraged: "
            "recorded causes, how many times seen, and whether it is "
            "hard-blocked."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "goal": {"type": "string"},
                "approach": {"type": "string", "description": "Optional: narrow to this approach."},
            },
            "required": ["goal"],
        },
    ),
    Tool(
        name="is_blocked",
        description=(
            "Whether a (goal, approach) pair is hard-blocked (3+ recorded "
            "failures). Advisory convenience — the actuators also enforce the "
            "block themselves against their `approach` label."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "goal": {"type": "string"},
                "approach": {"type": "string"},
            },
            "required": ["goal", "approach"],
        },
    ),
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


def build_server(deps: ToolDeps) -> Server:
    """Build the mc-agent MCP server over the given dependencies.

    The installed `mcp` SDK (2.0.0) replaced the older decorator-based
    registration API with a generic, method-name-keyed
    `Server.add_request_handler(method, params_type, handler)` mechanism.
    Handlers are registered against the JSON-RPC method names `"tools/list"`
    and `"tools/call"`.
    """
    server = Server("mc-agent")

    handlers = {
        "move_to": move_to,
        "mine": mine,
        "place": place,
        "craft": craft,
        "eat": eat,
        "abort": abort,
        "get_world_state": get_world_state,
        "find_blocks": find_blocks,
        "get_status": get_status,
        "record_failure": record_failure,
        "explain_failure": explain_failure,
        "is_blocked": is_blocked,
    }

    def _dispatch(name: str, arguments: dict):
        if name not in handlers:
            raise UnknownToolError(
                f"Unknown tool '{name}'. mc-agent exposes: {', '.join(sorted(handlers))}."
            )
        return handlers[name](deps, **arguments)

    async def on_list_tools(ctx, params: PaginatedRequestParams | None) -> ListToolsResult:
        return ListToolsResult(tools=_TOOL_DEFINITIONS)

    async def on_call_tool(ctx, params: CallToolRequestParams) -> CallToolResult:
        # Nothing from _dispatch is allowed to propagate: an unknown tool
        # name, bad/missing arguments (TypeError from **arguments), or a
        # downstream failure (dead leaf, dead LLM gateway during signature
        # normalization) all become an is_error CallToolResult carrying a
        # readable reason.
        #
        # Dispatch runs OFF the event loop (asyncio.to_thread): every leaf
        # call is a blocking queue.get (a move_to across real terrain can
        # legitimately take 60s) and signature normalization is a blocking
        # HTTP call. Run synchronously, one slow actuator froze the whole
        # server — no concurrent get_status, no tools/list, and no way for
        # Hermes to `abort` its own action when the user says stop.
        # Everything _dispatch reaches is thread-safe for overlapping calls:
        # LeafClient is explicitly multi-thread-safe (per-request response
        # slots), the sqlite connection is opened check_same_thread=False on
        # a serialized-mode SQLite, record_failure's read-modify-write is
        # serialized by its own lock, and ReflexEventLog locks internally.
        try:
            result = await asyncio.to_thread(_dispatch, params.name, params.arguments or {})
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
