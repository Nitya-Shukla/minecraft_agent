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

The supporting layers are implemented and tested: the Mineflayer leaf and its
primitives, the MCP tool surface, the SQLite memory layer, and the reflex
trigger logic. Two pieces are not yet wired end-to-end — the autonomous
plan/act/observe loop that drives a goal to completion, and the perception
fields most reflex triggers read — so today `set_goal` records a goal without
driving it, and only the low-health and low-food reflexes see real data.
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

Two things are deliberately unfinished and documented in-code rather than
papered over:

- **Perception is incomplete, so most Reflex triggers cannot fire yet.**
  `get_world_state` returns only `position`, `health`, `food`, `inventory` and
  `nearby_entities`. `Reflex.check()` also wants `air`, `fall_distance`,
  `hp_drop_this_tick`, `nearby_hostiles_within_4` and `threat_position`, which
  nothing produces. Access is defensive (safe defaults, no crash), but the
  drowning / falling / hp-drop / hostile-nearby triggers evaluate to False
  against real data — only the `health < 6` and `food < 6` conditions are live.
  A perception adapter extending `get_world_state` is required before Reflex can
  be trusted as the safety layer. See the comment above `Reflex.check()`.
- **There is no autonomous plan/act/observe loop yet.** `set_goal` creates an
  episode and returns; nothing ticks it toward completion, so `get_status` stays
  `acting` until `stop` is called. See the plan's "Post-Plan Note" and
  `docs/SMOKE_TEST.md`.

Also deferred (each needs real design work, not a mechanical fix): `craft()`'s
count reporting and crafting-table support, `place()`'s item selection for the
falling trigger, a real Reflex/Director preemption mechanism, and
`query_memory`'s FTS-over-facts behaviour (it currently LIKE-matches episodes
only).
