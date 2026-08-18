"""
Manual end-to-end smoke test. Requires:
  - Paper server running (server/setup_paper_server.sh)
  - OmniRoute server running on localhost:20128
  - mc-leaf's node_modules installed

Run: python3 scripts/run_smoke_test.py

--- Why this script differs from the plan's original sketch ---

The plan's original version of this script polled get_status() for up to
30*2s=60s waiting for the episode's state to move away from "acting" on its
own. That can never happen as written: Director.set_goal() (Task 15) only
creates an episode row and returns {accepted: True} -- there is no live
plan/act loop yet that ticks on its own and eventually calls
finish_episode(). That loop is explicitly out of scope for this whole plan
(see the plan's Post-Plan Note) and is deferred to future work. So
get_status() will correctly report "acting" for the entire polling window
every single time this script is run -- that's the expected result of what
is actually built so far, not a bug to chase.

This script instead proves the same thing the milestone actually cares
about -- that the real LeafClient, Director, memory DB, and OmniRoute
client are all wired together correctly end to end against live
infrastructure -- via mechanisms that actually exist today:

  1. set_goal() is exercised for real, which for real exercises the
     signature-normalization LLM call inside it (a real OmniRoute round
     trip), plus a real SQLite write (create_episode).
  2. get_status() is polled a few times to prove the DB round-trip and
     Director bookkeeping work repeatedly without crashing.
  3. director.stop() is then called manually -- the one real, working
     lifecycle transition that exists today -- and get_status() is polled
     once more to confirm the state genuinely flips from "acting" to
     "aborted". This is the actual proof of end-to-end wiring: a state
     change driven by a real method call, observed through a real
     get_status() read against a real DB row.
  4. Because set_goal() itself never touches the leaf client (it only
     touches memory + the normalization LLM call), a direct
     leaf.call("get_world_state", {}) is added so this single run also
     proves the live Minecraft connection works, in the same process, next
     to the Director/memory/LLM stack -- closing the gap that would
     otherwise leave the Minecraft connection completely unexercised by
     this "smoke test".
"""
import time

from mc_agent.leaf_client import LeafClient
from mc_agent.memory.db import get_connection, run_migrations
from mc_agent.omniroute_client import OmniRouteClient
from mc_agent.director import Director
from mc_agent.config import LEAF_DIR

STATUS_POLLS_BEFORE_STOP = 5
POLL_INTERVAL_SECONDS = 2


def main():
    leaf = LeafClient(LEAF_DIR)
    leaf.start()
    print("Waiting for mc-leaf's bot to spawn...")
    time.sleep(8)

    try:
        # Step 4 of the adjusted pass criteria: a direct, real call through the
        # full stack that isn't set_goal/get_status/stop, proving the live
        # Minecraft connection genuinely works in this same run.
        world_state = leaf.call("get_world_state", {})
        print("get_world_state:", world_state)
        assert "position" in world_state, "get_world_state did not return a position -- bot may not be spawned"

        conn = get_connection()
        run_migrations(conn)
        omniroute = OmniRouteClient()
        director = Director(leaf_client=leaf, conn=conn, omniroute=omniroute)

        # Exercises the real signature-normalization LLM call inside set_goal
        # (a real OmniRoute round trip) plus a real episode write.
        result = director.set_goal("get wood")
        print("set_goal:", result)
        assert result["accepted"] is True
        assert result["goal_id"] is not None
        goal_id = result["goal_id"]

        # There is no live plan/act loop yet (see module docstring), so this is
        # expected to show "acting" on every poll -- proving the Director/DB
        # plumbing works repeatedly without crashing, not that the goal
        # progresses on its own.
        for i in range(STATUS_POLLS_BEFORE_STOP):
            status = director.get_status(goal_id)
            print(f"status (poll {i + 1}/{STATUS_POLLS_BEFORE_STOP}):", status)
            assert status["state"] == "acting"
            time.sleep(POLL_INTERVAL_SECONDS)

        # The real proof of end-to-end lifecycle wiring: manually drive the one
        # state transition that actually exists today (stop -> aborted), then
        # confirm get_status() observes it through a real DB read.
        stop_result = director.stop(goal_id, reason="smoke test complete")
        print("stop:", stop_result)
        assert stop_result["stopped"] is True

        final_status = director.get_status(goal_id)
        print("status (after stop):", final_status)
        assert final_status["state"] == "aborted"

        print("SMOKE_TEST_COMPLETE")
    finally:
        leaf.stop()


if __name__ == "__main__":
    main()
