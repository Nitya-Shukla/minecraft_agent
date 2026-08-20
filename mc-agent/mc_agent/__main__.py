"""Runnable entrypoint: wire the real components together and serve MCP over stdio.

Run it with either:

    uv run python -m mc_agent
    uv run mc-agent          # via [project.scripts] in pyproject.toml

Hermes (or any MCP client) launches that command and talks JSON-RPC over the
process's stdin/stdout. NOTHING ELSE MAY WRITE TO STDOUT while serving --
`stdio_server()` points fd 1 at stderr for the duration precisely so stray
prints miss the wire, but code that captured `sys.stdout` earlier could still
corrupt the stream. Log to stderr.

What gets wired (there is no Director any more -- Hermes is the agent):
  * LeafClient -> the shared mc-leaf daemon on its Unix socket (connected,
    spawning the daemon first if nothing is listening; the daemon's bot is
    the ONE Minecraft player, shared with the Hermes chat plugin)
  * SQLite memory DB, opened and migrated (failures + signature_cache only)
  * OmniRouteClient -- used ONLY for signature normalization in the failure index
  * ReflexEventLog + ReflexRunner -- the in-process safety layer, started here,
    unstoppable per spec section 4
  * the MCP tool surface over all of the above, served on stdio
"""

import asyncio
import logging
import sys
from pathlib import Path

from mcp.server.stdio import stdio_server

from mc_agent.config import LEAF_DIR, LEAF_SOCKET_PATH, MEMORY_DB_PATH
from mc_agent.leaf_client import LeafClient
from mc_agent.mcp_server import ToolDeps, build_server
from mc_agent.memory.db import get_connection, run_migrations
from mc_agent.omniroute_client import OmniRouteClient
from mc_agent.reflex import ReflexEventLog, ReflexRunner

log = logging.getLogger("mc_agent")


def build_deps(
    db_path: Path | None = None,
    leaf_dir: Path | None = None,
    start_leaf: bool = True,
    socket_path: Path | None = None,
) -> tuple[ToolDeps, LeafClient, ReflexRunner]:
    """Construct the real dependencies for the tool surface, plus the
    ReflexRunner over the same leaf.

    The LeafClient runs in shared-daemon mode: it connects to the mc-leaf
    daemon's Unix socket (default MC_LEAF_SOCKET / ~/.mc-agent/leaf.sock)
    and spawns the daemon first if nothing is listening. The daemon's single
    bot both acts (this process) and talks (the Hermes chat plugin, a second
    client on the same socket).

    Returns the LeafClient alongside so the caller can disconnect it on
    shutdown, and the ReflexRunner so the caller can assert on it. The
    runner is only STARTED when the leaf is (each reflex tick is a leaf
    call, and LeafClient auto-reconnects on call -- spawning the daemon if
    needed -- so ticking without start_leaf would create a bot connection
    nobody asked for).

    `start_leaf=False` exists so the wiring can be exercised in a unit test
    without spawning Node and connecting to a live Minecraft server.
    """
    leaf = LeafClient(leaf_dir or LEAF_DIR,
                      socket_path=socket_path or LEAF_SOCKET_PATH)
    if start_leaf:
        try:
            leaf.start()
        except Exception:
            # The Minecraft server being down at startup is a NORMAL
            # condition (spec section 6: auto-reconnect with backoff), not a
            # reason to die and take every Minecraft tool away until someone
            # restarts the gateway. call() reconnects -- spawning the daemon
            # if needed -- with backoff on demand, so serving with a
            # currently-down leaf is exactly the designed degraded mode:
            # tools answer with a readable "leaf down, retrying in Ns" until
            # the server comes up.
            log.warning("mc-leaf is not reachable at startup; serving anyway "
                        "(calls will reconnect with backoff)", exc_info=True)

    conn = get_connection(db_path or MEMORY_DB_PATH)
    run_migrations(conn)

    # ONLY for signature normalization in the failure index (goal/approach
    # text -> stable slug). No planning LLM calls happen in this process.
    omniroute = OmniRouteClient()

    # The safety layer (spec section 4): ticks continuously on its own daemon
    # thread, preempts in-flight actuator calls via the abort primitive, and
    # is never stopped by anything. It dies only with the process. Counted
    # firings land in the event log, which get_status reports to Hermes.
    reflex_log = ReflexEventLog()
    runner = ReflexRunner(leaf, observer=reflex_log)
    if start_leaf:
        runner.start()

    deps = ToolDeps(leaf=leaf, conn=conn, omniroute=omniroute, reflex_log=reflex_log)
    return deps, leaf, runner


async def _serve(server) -> None:
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


def main() -> None:
    logging.basicConfig(level=logging.INFO, stream=sys.stderr)

    deps, leaf, _runner = build_deps()
    server = build_server(deps)
    log.info(
        "mc-agent MCP server ready on stdio (leaf socket: %s, leaf dir: %s); "
        "reflex ticking", LEAF_SOCKET_PATH, LEAF_DIR,
    )
    try:
        asyncio.run(_serve(server))
    finally:
        # The leaf daemon is SHARED (the Hermes chat plugin talks through the
        # same bot) and deliberately outlives this process -- the bot staying
        # online is the design now, not a ghost to fear. close() therefore
        # only disconnects; what it still must do is LATCH shutdown: the
        # unstoppable reflex thread's next tick would otherwise race this
        # teardown and re-dial (or even spawn a daemon) just before exit.
        # After close(), any late reflex call gets a clear "leaf client is
        # closed" error instead of a fresh connection.
        leaf.close()


if __name__ == "__main__":
    main()
