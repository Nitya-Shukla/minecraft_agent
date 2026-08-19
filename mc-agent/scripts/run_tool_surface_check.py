#!/usr/bin/env python3
"""End-to-end check of the mc-agent MCP tool surface against live infrastructure.

This replaces the old run_smoke_test.py / run_goal.py, which drove the deleted
Director loop. There is no agent in this process any more — Hermes is the
agent — so what this script proves is exactly what Hermes will rely on: the
tools themselves, driven through the REAL registered MCP handlers
(build_server -> tools/call), against a live Paper server.

    Steps: spawn leaf -> wait for the bot to be in-world -> get_world_state ->
    find_blocks -> move_to (toward the nearest found block) -> mine it ->
    failure-index round trip (record x3 -> is_blocked -> labeled actuator
    refused, unlabeled actuator executes) -> get_status (reflex events).

Requirements:
  * the Paper server running (see README);
  * mc-leaf npm deps installed;
  * the OmniRoute gateway running — needed ONLY for the failure-index steps
    (signature normalization); everything before them works without it.

The failure-index steps use a THROWAWAY temp database, so this script never
writes to (or blocks anything in) the real ~/.mc-agent/memory.db.

Run from the mc-agent/ directory:

    uv run python scripts/run_tool_surface_check.py
"""

import asyncio
import json
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp.server.context import ServerRequestContext
from mcp.types import CallToolRequestParams

from mc_agent.__main__ import build_deps, build_server

SPAWN_GRACE = 30.0  # Node start + login + chunk load is typically 5-15s
FIND_NAMES = ["oak_log", "birch_log", "spruce_log", "dirt", "stone", "grass_block"]
THROWAWAY_GOAL = "tool surface check goal"
THROWAWAY_APPROACH = "tool surface check approach"


def _ctx(method: str) -> ServerRequestContext:
    return ServerRequestContext(
        session=None, lifespan_context={}, protocol_version="2026-06-18", method=method,
    )


class ToolCaller:
    def __init__(self, server):
        self._entry = server.get_request_handler("tools/call")
        self.failures: list[str] = []

    def call(self, name: str, args: dict, expect_error: bool = False):
        """Call one tool through the real registered handler. Returns the
        parsed payload, or None on an is_error result. `expect_error` flips
        the pass/fail accounting for steps that SHOULD produce is_error."""
        result = asyncio.run(
            self._entry.handler(
                _ctx("tools/call"), CallToolRequestParams(name=name, arguments=args)
            )
        )
        text = result.content[0].text
        is_error = bool(result.is_error)
        marker = "ERR" if is_error else "ok "
        print(f"  [{marker}] {name}({json.dumps(args)[:120]})")
        print(f"        -> {text[:400]}")
        if is_error != expect_error:
            self.failures.append(f"{name}: unexpected {'error' if is_error else 'success'}: {text[:200]}")
        return None if is_error else json.loads(text)


def main() -> int:
    tmpdir = tempfile.mkdtemp(prefix="mc-agent-tool-check-")
    print(f"== building real components (throwaway DB in {tmpdir}) ==")
    deps, leaf, runner = build_deps(db_path=Path(tmpdir) / "memory.db")
    server = build_server(deps)
    tc = ToolCaller(server)

    try:
        # -- 1. wait for the bot to actually be in-world ---------------------
        print("== waiting for spawn ==")
        deadline = time.monotonic() + SPAWN_GRACE
        status = None
        while time.monotonic() < deadline:
            status = tc_quiet_status(deps)
            if status is not None:
                break
            time.sleep(0.5)
        if status is None:
            print(f"FAIL: bot did not spawn within {SPAWN_GRACE}s")
            return 1
        print(f"  spawned at {status['position']}")

        # -- 2. perception ----------------------------------------------------
        print("== get_world_state ==")
        world = tc.call("get_world_state", {})
        if world is not None:
            print(f"  position={world.get('position')} health={world.get('health')} "
                  f"food={world.get('food')} notable_blocks={world.get('notable_blocks')}")

        print("== find_blocks ==")
        found = tc.call("find_blocks", {"names": FIND_NAMES, "radius": 48, "count": 8})
        target = None
        if found is not None:
            print(f"  {len(found['blocks'])} blocks found; unknown_names={found['unknown_names']}")
            if found["blocks"]:
                target = found["blocks"][0]  # nearest first

        # -- 3. actuators: move toward the nearest found block, then mine it --
        if target is not None:
            pos = target["position"]
            print(f"== move_to (toward nearest {target['name']} at {pos}) ==")
            tc.call("move_to", {"x": pos["x"], "y": pos["y"] + 1, "z": pos["z"]})
            print(f"== mine ({target['name']}) ==")
            tc.call("mine", {"x": pos["x"], "y": pos["y"], "z": pos["z"]})
        else:
            print("== no findable block nearby; falling back to a relative move ==")
            p = status["position"]
            tc.call("move_to", {"x": p["x"] + 3, "y": p["y"], "z": p["z"]})

        # -- 4. failure index round trip (throwaway DB, real normalization) ---
        print("== failure index: record x3 -> is_blocked -> structural refusal ==")
        for i in range(3):
            tc.call("record_failure", {
                "goal": THROWAWAY_GOAL,
                "approach": THROWAWAY_APPROACH,
                "cause": f"scripted failure {i + 1} (tool surface check)",
                "evidence": {"scripted": True},
            })
        blocked = tc.call("is_blocked", {"goal": THROWAWAY_GOAL, "approach": THROWAWAY_APPROACH})
        if blocked is not None and blocked.get("blocked") is not True:
            tc.failures.append(f"is_blocked should be true after 3 failures, got {blocked}")
        tc.call("explain_failure", {"goal": THROWAWAY_GOAL})

        # Re-read the position rather than reusing the one captured before the
        # mine: breaking the block underfoot drops the bot several blocks, and
        # a move_to aimed at where it *used* to be is unreachable -- pathfinder
        # then searches for the full LEAF_ACTION_TIMEOUT (60s) rather than
        # failing fast. These two calls only need a trivially reachable target;
        # the bot's current position is one.
        fresh = tc.call("get_status", {}) or {}
        p = fresh.get("position") if isinstance(fresh.get("position"), dict) else status["position"]
        print("-- labeled actuator call must be REFUSED (structured, not is_error) --")
        refusal = tc.call("move_to", {"x": p["x"], "y": p["y"], "z": p["z"],
                                      "approach": THROWAWAY_APPROACH})
        if refusal is not None and not (refusal.get("blocked") and refusal.get("executed") is False):
            tc.failures.append(f"labeled move_to should be refused, got {refusal}")

        print("-- unlabeled actuator call must still execute (documented limitation) --")
        unlabeled = tc.call("move_to", {"x": p["x"], "y": p["y"], "z": p["z"]})
        if unlabeled is not None and "blocked" in unlabeled:
            tc.failures.append(f"unlabeled move_to must never be blocked, got {unlabeled}")

        # -- 5. status: hp/hunger/position + whatever reflex did meanwhile ----
        print("== get_status ==")
        final = tc.call("get_status", {})
        if final is not None:
            print(f"  hp={final['hp']} hunger={final['hunger']} position={final['position']}")
            print(f"  reflex_events ({len(final['reflex_events'])}): {final['reflex_events']}")
        if not runner.is_alive():
            tc.failures.append("reflex runner is not alive at the end of the run")

        print()
        if tc.failures:
            print(f"FAIL ({len(tc.failures)} problems):")
            for f in tc.failures:
                print(f"  - {f}")
            return 1
        print("PASS: full tool surface exercised against live infrastructure")
        return 0
    finally:
        # close() latches shutdown so the unstoppable reflex thread cannot
        # re-dial just before exit. It only disconnects: the leaf daemon is
        # shared (the Hermes chat plugin talks through the same bot) and
        # deliberately stays up -- the bot remaining online is by design.
        leaf.close()


def tc_quiet_status(deps):
    """Poll perception directly (no handler noise) until the bot is in-world."""
    try:
        world = deps.leaf.call("get_world_state", {}, timeout=2.0)
    except Exception:
        return None
    if isinstance(world, dict) and isinstance(world.get("position"), dict):
        return {"position": world["position"]}
    return None


if __name__ == "__main__":
    sys.exit(main())
