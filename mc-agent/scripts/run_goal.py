"""Run one real goal against live infrastructure and watch what the bot does.

    python3 scripts/run_goal.py "get wood" 300

Requires the Paper server and the OmniRoute gateway to be running (see
README). Unlike scripts/run_smoke_test.py -- which proves the wiring in a
short fixed window -- this gives the loop enough wall-clock to actually
execute steps, and prints the episode's full step list at the end.

A plan/act cycle costs roughly 15-45s against the free fast model, so a
useful window is minutes, not seconds. Ctrl-C stops the goal and shuts the
bot down cleanly.
"""
import json
import logging
import os
import sqlite3
import sys
import time

from mc_agent.__main__ import build_director
from mc_agent.config import MEMORY_DB_PATH

SPAWN_WAIT_SECONDS = 8
POLL_SECONDS = 5


def main():
    goal = sys.argv[1] if len(sys.argv) > 1 else "get wood"
    window = float(sys.argv[2]) if len(sys.argv) > 2 else 300.0

    logging.basicConfig(level=logging.INFO, stream=sys.stderr,
                        format="%(asctime)s %(levelname)s %(message)s")

    director, leaf, runner = build_director()
    print(f"Waiting {SPAWN_WAIT_SECONDS}s for the bot to spawn...", flush=True)
    time.sleep(SPAWN_WAIT_SECONDS)

    goal_id = None
    try:
        print("world:", json.dumps(leaf.call("get_world_state", {}))[:400], flush=True)

        started = time.monotonic()
        result = director.set_goal(goal)
        print(f"set_goal ({time.monotonic() - started:.1f}s): {result}", flush=True)
        if not result.get("accepted"):
            return
        goal_id = result["goal_id"]

        deadline = time.monotonic() + window
        while time.monotonic() < deadline:
            status = director.get_status(goal_id)
            print(f"[{time.monotonic() - started:6.1f}s] state={status['state']!r} "
                  f"step={status.get('current_step')!r} hp={status.get('hp')} "
                  f"pos={status.get('position')}", flush=True)
            if status["state"] in ("done", "aborted", "blocked"):
                print("Loop reached a terminal state on its own.", flush=True)
                break
            time.sleep(POLL_SECONDS)
    except KeyboardInterrupt:
        print("\ninterrupted", flush=True)
    finally:
        if goal_id:
            final = director.get_status(goal_id)
            if final["state"] not in ("done", "aborted", "blocked"):
                print("stopping:", director.stop(goal_id, reason="run_goal window over"), flush=True)
            _report(goal_id)
        # close() rather than stop(): it latches shutdown so the reflex thread,
        # which has no stop of its own by design, cannot respawn a ghost bot on
        # its way out.
        leaf.close()


def _report(goal_id):
    conn = sqlite3.connect(str(MEMORY_DB_PATH))
    conn.row_factory = sqlite3.Row
    episode = conn.execute(
        "select * from episodes order by rowid desc limit 1").fetchone()
    if episode is None:
        return
    final_state = json.loads(episode["final_state_json"] or "{}")
    steps = final_state.get("steps", [])

    print(f"\n=== episode {episode['id']}: outcome={episode['outcome']!r} "
          f"cause={episode['death_cause']!r}")
    print(f"=== steps executed: {len(steps)}")
    for step in steps:
        print("   ", json.dumps(step)[:250])
    print("=== reflex firings:", final_state.get("reflex_counts") or "none")
    failures = [dict(r) for r in conn.execute("select * from failures")]
    print("=== failure index:", failures or "empty")


if __name__ == "__main__":
    main()
