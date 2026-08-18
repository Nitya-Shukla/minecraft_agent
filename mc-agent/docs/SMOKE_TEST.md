# mc-agent Smoke Test

## Before running

1. Start the Paper server: `cd server/paper && java -jar paper.jar --nogui &` (wait ~15-20s for it to finish loading the world)
2. Start OmniRoute: `omniroute serve &` (check with `omniroute status` or `curl localhost:20128/v1/models`)
3. Install mc-leaf deps once: `cd mc-leaf && npm install`
4. Install mc-agent in editable mode once: `cd mc-agent && pip install -e .` (or use the repo's existing `.venv`)

## Run

```bash
cd mc-agent
python3 scripts/run_smoke_test.py
```

## What this actually proves

This script wires together the real `LeafClient` (talking to the live Paper
server via mc-leaf), the real `Director`, the real SQLite memory DB, and the
real `OmniRouteClient` (talking to the live local OmniRoute gateway) in one
process, and drives them through every lifecycle transition that actually
exists in the codebase today.

**A note on why this doc's pass criteria differ from the plan's original
sketch:** the plan's original criterion was "`get_status` polls show a state
transition away from the initial state within the polling window." That is
not achievable given what's actually built: `Director.set_goal()` (Task 15)
only creates an episode row and returns `{accepted: True}` — there is no live
plan/act loop yet that ticks on its own and eventually calls
`finish_episode()`. That loop is explicitly out of scope for this whole plan
(see the plan's "Post-Plan Note" — it's deferred to future work). Without
anything external driving it, `get_status(goal_id)`'s state will correctly
stay `"acting"` for the entire polling window every time this script is run.
That is the expected, correct result of what exists today, not a failure to
chase.

## Pass criteria

1. `get_world_state` prints a real position/health/food/inventory/nearby-
   entities reading from the live Minecraft world (proves the live Paper
   connection works, independent of `set_goal`/`get_status`/`stop`, since
   `set_goal` itself never touches the leaf client).
2. `set_goal` prints `accepted: True` with a real `goal_id` — this exercises
   a real OmniRoute LLM round trip (the signature-normalization call inside
   `set_goal`) and a real SQLite episode write.
3. Each `status (poll N/5)` line shows `state: acting`, repeated across all
   5 polls without the script crashing — proving the Director/DB plumbing
   works end to end, repeatedly, against live infrastructure. (It is
   *expected* to stay `acting` the whole time — see above.)
4. `stop` prints `stopped: True`, and the following `status (after stop)`
   line shows `state: aborted` — this is the actual proof that the live
   components are wired together correctly end to end: a real state
   transition, driven by a real method call, observed through a real
   `get_status()` read against a real DB row.
5. Script prints `SMOKE_TEST_COMPLETE`.

Run this before considering any milestone "done" per the design spec's
testing strategy (Section 7, item 4). Not run in CI — it needs a live LLM
call and a running world.

## Example passing output

```
Waiting for mc-leaf's bot to spawn...
get_world_state: {'position': {'x': -222.5, 'y': 74, 'z': 167.5}, 'health': 20, 'food': 20, 'inventory': [], 'nearby_entities': [{'type': 'hostile', 'name': 'skeleton', 'distance': 13.94}]}
set_goal: {'goal_id': '41579571-c52b-411c-9201-3beb8ce86b5c', 'accepted': True}
status (poll 1/5): {'state': 'acting', 'current_step': None, 'hp': None, 'hunger': None, 'position': None}
status (poll 2/5): {'state': 'acting', 'current_step': None, 'hp': None, 'hunger': None, 'position': None}
status (poll 3/5): {'state': 'acting', 'current_step': None, 'hp': None, 'hunger': None, 'position': None}
status (poll 4/5): {'state': 'acting', 'current_step': None, 'hp': None, 'hunger': None, 'position': None}
status (poll 5/5): {'state': 'acting', 'current_step': None, 'hp': None, 'hunger': None, 'position': None}
stop: {'stopped': True}
status (after stop): {'state': 'aborted', 'current_step': None, 'hp': None, 'hunger': None, 'position': None}
SMOKE_TEST_COMPLETE
```
