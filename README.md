# mc-agent

An AI agent that plays Minecraft as a Mineflayer bot, commanded through
[Hermes](https://github.com/NousResearch/hermes) over MCP and powered by LLMs
routed through a local OmniRoute gateway. It reads the world as structured data
(blocks, entities, inventory — never pixels), takes goals from a human in chat
rather than inventing its own curriculum, survives short-timescale threats via a
non-LLM reflex layer (LLM turns are far too slow for combat/fall/drowning
reactions), and remembers what it has tried so a failed approach seen three
times is structurally blocked from being tried again.

Design spec: [`docs/superpowers/specs/2026-08-18-mc-agent-design.md`](docs/superpowers/specs/2026-08-18-mc-agent-design.md).
Implementation plan and build history:
[`docs/superpowers/plans/2026-08-18-mc-agent-implementation.md`](docs/superpowers/plans/2026-08-18-mc-agent-implementation.md).

## Status

All layers are implemented and unit-tested end-to-end against fakes: the
Mineflayer leaf and its primitives (including `abort` for preemption), the MCP
tool surface, the SQLite memory layer, the Director's plan/act/observe loop,
and the Reflex safety loop.

- `set_goal` now actually drives the goal: it returns immediately and a
  background loop observes (world state + reflex notes + memory), asks the
  fast-tier LLM for one next action under a strict JSON contract, validates it
  defensively (fences/prose/None/truncated JSON/unknown actions all survive),
  executes it via the leaf, and terminates honestly (done / blocked / aborted,
  with guards against spinning forever on LLM calls).
- Reflex ticks continuously on its own thread (rate in
  `mc_agent/config.py:REFLEX_TICK_HZ`), computes HP drop by diffing successive
  ticks, preempts in-flight primitives via `abort`, and hands the Director a
  plain observation note. It is never stoppable — `stop` only interrupts the
  Director. Three firings of the same trigger in one episode auto-abort it
  into the failure index.
- The hard-block gate is enforced both at `set_goal` (against an optional
  `approach_hint`, now exposed in the tool schema) and inside the loop against
  the approach the planner actually declares.
- `get_status` reports real hp/hunger/position (degrading to `"unknown"` when
  the leaf is unreachable) and the last reflex event; `query_memory` does
  keyword search over episodes **and** facts.

**The full pipeline has not yet been proven against live infrastructure**
(real Paper server + real OmniRoute model): the integration and smoke tiers
below are the required next validation step.
[Known gaps](#known-gaps) below is the precise, current list.

## Layout

| Path | What it is |
|---|---|
| `mc-agent/` | Python: Director, Reflex, Memory (SQLite), MCP server, entrypoint |
| `mc-leaf/` | Node: thin Mineflayer executor exposing dumb primitives over stdio JSON-RPC |
| `server/` | Paper 1.21.4 local dev server + setup script |
| `scripts/` | Throwaway spikes (e.g. the pathfinder-vs-1.21.4 validation spike) |

Everything requiring judgment is Python; the Node leaf holds no state beyond the
live game connection and makes no decisions.

## Prerequisites

**1. Paper server (Minecraft 1.21.4, offline-mode, localhost).** One-time setup:

```bash
./server/setup_paper_server.sh
```

Then start it (leave it running; ~15-20s to load the world):

```bash
cd server/paper && java -Dpaper.disableSparkAutostart=true -jar paper.jar --nogui
```

The setup script writes `server.properties` with `online-mode=false`,
`spawn-protection=0`, and RCON enabled (`rcon.port=25575`,
`rcon.password=test`) — the integration tests need RCON to summon mobs and
teleport the bot. It also disables the spark profiler, which otherwise crashes
the JVM 30-90s after startup.

**2. OmniRoute gateway** (local LLM router, free-tier rotation):

```bash
omniroute serve            # then verify:
curl localhost:20128/v1/models
```

The base URL and model tier live in `mc-agent/mc_agent/config.py`
(`OMNIROUTE_BASE_URL`, `FAST_MODEL`).

**3. Node deps for the leaf** (once):

```bash
cd mc-leaf && npm install
```

`mineflayer-pathfinder` is pinned to a specific git commit, not an npm
release — the published npm
build is years stale and does not work against 1.21.4.

**4. Python deps** (once). The project uses `uv`:

```bash
cd mc-agent && uv sync
```

Requires Python 3.12+ and `mcp>=2.0.0` (the 2.x `Server.add_request_handler`
API; the 1.x decorator API is incompatible).

## Running the MCP server (this is how Hermes connects)

```bash
cd mc-agent
uv run python -m mc_agent     # or: uv run mc-agent
```

`mc_agent/__main__.py` constructs the real `LeafClient` (spawning `mc-leaf`,
which logs a bot into the running Paper server), opens and migrates the SQLite
memory DB at `~/.mc-agent/memory.db`, constructs the `OmniRouteClient`, wires all
three into a `Director`, and serves the six MCP tools over stdio. It speaks
JSON-RPC on stdout, so **nothing else may print to stdout** while it runs — logs
go to stderr.

Point Hermes at it as a stdio MCP server, e.g.:

```json
{
  "mcpServers": {
    "mc-agent": {
      "command": "uv",
      "args": ["run", "python", "-m", "mc_agent"],
      "cwd": "/path/to/mc-agent/mc-agent"
    }
  }
}
```

The six tools (see spec Section 5) are `set_goal`, `get_status`, `stop`,
`query_memory`, `list_skills`, `explain_failure`. All of them return a
structured error string rather than raising, so Hermes always has something it
can relay as a sentence.

## Tests

**Unit tier — fast, no live infrastructure, safe to run constantly:**

```bash
cd mc-agent && uv run pytest tests/
```

Integration tests are excluded by default (`addopts = ["-m", "not integration"]`
in `pyproject.toml`) precisely because they mutate the live world and burn real
LLM calls.

**Integration tier — needs the Paper server AND the OmniRoute gateway running:**

```bash
cd mc-agent && uv run pytest tests/ -m integration
```

This runs the reflex chaos test (spec Section 7, item 3 — the highest-scrutiny
safety path), which summons a creeper next to the bot, teleports it, fills
terrain, and toggles game rules via **RCON**, so the server must have
`enable-rcon=true` / `rcon.port=25575` / `rcon.password=test` (the setup script
sets these) and the `mcrcon` Python package installed (it's a declared
dependency, so `uv sync` covers it). It also runs the OmniRoute client test,
which makes a real LLM call. Expect real wall-clock time, and expect the world
to be modified.

**mc-leaf (Node) tests:**

```bash
cd mc-leaf
node --test test/primitives.unit.test.mjs         # no server needed
node --test test/primitives.integration.test.mjs  # needs the live Paper server
```

The integration file drives `move_to` / `mine` / `place` / `craft` / `eat` /
`get_world_state` against the real protocol; each test spawns its own leaf
process and waits ~8s for the bot to appear in-world.

**End-to-end smoke test** — one full goal lifecycle against live everything:
see [`mc-agent/docs/SMOKE_TEST.md`](mc-agent/docs/SMOKE_TEST.md) for how to run
`mc-agent/scripts/run_smoke_test.py` and what its pass criteria actually prove.
Run it before calling any milestone finished. Not in CI: it needs a live LLM
call and a running world.

## Known gaps

Honest list of what still isn't done or proven:

- **No live-infrastructure validation of the new loops yet.** Every Director
  and Reflex behavior is proven against fakes only. The reflex chaos tests
  (including the new real-preemption test) and the end-to-end smoke test have
  not been run against a live Paper server + OmniRoute since the loops landed.
  In particular, `REFLEX_TICK_HZ = 10` is a reasoned default (transport
  measured at ~21k calls/s against an echo process; mineflayer's real per-call
  cost is unmeasured), not a measured one.
- **No line-of-sight on the hostile trigger.** The pinned mineflayer has no
  reliable entity-LoS API, so the spec's "hostile within 4 + LoS" trigger
  fires on distance alone (deviation documented above `Reflex.check()`). It
  can waste a retreat on a mob behind a wall; it cannot miss one in the open.
- **`priority: "urgent"` preempts; there is no queue.** A normal `set_goal`
  while a goal is running is refused (`busy`); `urgent` aborts the running
  goal and starts. Nothing ever queues goals.
- **Goal ids do not survive restarts.** They are session-scoped handles;
  `get_status` on an unknown id says so explicitly and points at
  `query_memory` for the durable episode record.
- **The falling mitigation is still item-blind.** `place_block_underneath`
  calls `place` with `item: null`, which safely returns `placed: false` when
  nothing suitable is held — the bot detects the fall but usually cannot yet
  catch itself.
- **No last-safe-position tracking.** Spec §4's "flee toward
  last-safe-position" is approximated: the flee target is computed as
  directly-away-from-the-threat when a threat position is known, else a
  vertical retreat (documented above `_ACTIONS` in `mc_agent/reflex.py`,
  alongside the LoS and 20→10 Hz deviations). The "HP < 6 → eat if
  available, else flee" half of that spec row IS implemented.
- **`craft()`'s positive path is unverified against a live server.** It now
  reports the honest inventory delta (never the requested count) and retries
  recipes against a crafting table within reach, but only the failure paths
  are covered by unit tests; the live crafting test
  (`tests/integration/test_reflex_chaos.py::test_craft_reports_the_honest_inventory_delta`)
  has not yet been run against a real Paper server. Note also that
  `bot.craft(recipe, count, ...)`'s `count` is recipe *executions*, not output
  items (1 log → 4 planks per execution) — the honest delta in the result is
  what the Director should trust.

Also deferred (each needs real design work, not a mechanical fix): skill
promotion/reuse in the loop (the skills store is read via `list_skills` but
the Director does not yet promote or replay skills), and `eta_estimate` in
`get_status`.
