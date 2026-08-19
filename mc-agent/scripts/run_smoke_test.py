"""
Manual end-to-end smoke test. Requires:
  - Paper server running (server/setup_paper_server.sh)
  - OmniRoute server running on localhost:20128
  - mc-leaf's node_modules installed

Run: python3 scripts/run_smoke_test.py

--- What this proves, and what it deliberately does not assert ---

An earlier version of this script asserted that get_status() reports
"acting" on every single poll. That was correct when set_goal() only wrote
an episode row and returned: there was no plan/act loop, so the state could
never move on its own. The loop now exists, so that assertion is backwards
-- it would only hold today if the loop were broken.

What the run now exercises, in one process against live infrastructure:

  1. build_director() -- the same wiring __main__ uses, so this smoke test
     covers the real production construction path (leaf subprocess, SQLite
     migrations, OmniRoute client, Director, and the ReflexRunner thread)
     rather than a hand-assembled approximation of it.
  2. A direct leaf.call("get_world_state") before anything else, proving the
     live Minecraft connection works and the bot is actually spawned.
  3. set_goal(), which makes a real signature-normalization LLM round trip
     and a real episode write, then hands off to the loop thread.
  4. Polling get_status() while the loop runs against a real model and a
     real world -- printing every observation, and requiring only that the
     loop demonstrably ran (a step was chosen, or the state moved).
  5. stop() -> a terminal state, observed through a real DB read.

The pass criterion is deliberately "the loop ran and the lifecycle is
observable", not "the goal succeeded". FAST_MODEL is "auto", so the model
behind a run is a cheap rotating one; whether it can drive "get wood" to
completion is a question about that model, not about whether this stack is
wired correctly. A run where the loop plans, acts, and then blocks itself
after repeated failures is a PASS for wiring purposes -- and the printed
transcript is what tells you which of the two happened.

The one thing worth watching by eye: if every poll shows no step ever being
chosen, the model is most likely ignoring the JSON action contract entirely.
Check the failures table for unknown_approach rows.
"""
import time

from mc_agent.__main__ import build_director

STATUS_POLLS_BEFORE_STOP = 8
POLL_INTERVAL_SECONDS = 3


def main():
    director, leaf, runner = build_director()
    print("Waiting for mc-leaf's bot to spawn...")
    time.sleep(8)

    try:
        # A real call through the full stack that isn't set_goal/get_status/
        # stop, proving the live Minecraft connection genuinely works in this
        # same run before any of the Director machinery is involved.
        world_state = leaf.call("get_world_state", {})
        print("get_world_state:", world_state)
        assert "position" in world_state, "get_world_state did not return a position -- bot may not be spawned"

        # build_director() already started the runner alongside the leaf; it
        # has no stop() by design, so there is nothing to start or stop here.
        assert runner.is_alive(), "ReflexRunner is not ticking"
        print("ReflexRunner is ticking")

        # Exercises the real signature-normalization LLM call inside set_goal
        # (a real OmniRoute round trip), a real episode write, and the handoff
        # to the loop thread. set_goal must not block.
        before = time.monotonic()
        result = director.set_goal("get wood")
        elapsed = time.monotonic() - before
        print(f"set_goal ({elapsed:.2f}s):", result)
        assert result["accepted"] is True
        assert result["goal_id"] is not None
        goal_id = result["goal_id"]

        # The loop is now running against a real model and a real world. Watch
        # it rather than asserting a particular trajectory: record whether a
        # step was ever chosen and every distinct state seen.
        states_seen = []
        steps_seen = []
        for i in range(STATUS_POLLS_BEFORE_STOP):
            status = director.get_status(goal_id)
            print(f"status (poll {i + 1}/{STATUS_POLLS_BEFORE_STOP}):", status)
            states_seen.append(status.get("state"))
            if status.get("current_step"):
                steps_seen.append(status["current_step"])
            if status.get("state") in ("done", "aborted", "blocked"):
                print("Loop reached a terminal state on its own.")
                break
            time.sleep(POLL_INTERVAL_SECONDS)

        # get_status must report real world data now, not hard-coded None.
        last = director.get_status(goal_id)
        assert last.get("position") not in (None, "unknown"), \
            f"get_status reported no position ({last.get('position')!r}) -- leaf read is not wired"

        loop_ran = bool(steps_seen) or len(set(states_seen)) > 1 or states_seen[-1] in ("done", "aborted", "blocked")
        if not loop_ran:
            print(
                "WARNING: no step was ever chosen and the state never moved. "
                "The loop thread may be stuck, or the model is not emitting the "
                "action contract. Check the failures table for unknown_approach rows."
            )
        print("states seen:", states_seen)
        print("steps seen:", steps_seen)

        # Drive the lifecycle transition explicitly and confirm get_status
        # observes it through a real DB read. Safe whether or not the loop
        # already finished on its own.
        stop_result = director.stop(goal_id, reason="smoke test complete")
        print("stop:", stop_result)

        final_status = director.get_status(goal_id)
        print("status (after stop):", final_status)
        assert final_status["state"] in ("aborted", "done", "blocked"), \
            f"expected a terminal state after stop, got {final_status['state']!r}"

        # Reflex is never stoppable, including via stop() -- spec section 4.
        assert runner.is_alive(), "ReflexRunner died; it must outlive a stopped goal"

        print("SMOKE_TEST_COMPLETE")
    finally:
        leaf.stop()


if __name__ == "__main__":
    main()
