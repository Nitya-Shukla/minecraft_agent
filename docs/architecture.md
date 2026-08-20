# Architecture & design notes

How this thing is put together and why. For getting it running, see the
[README](../README.md).

Minecraft **tools** for [Hermes Agent](https://github.com/NousResearch/hermes-agent),
exposed over MCP. Hermes is the agent — it plans, remembers, converses, and
improves its own skills. mc-agent is deliberately not an agent any more: it is
the set of things Hermes cannot do from chat:

1. **Actuation & perception** — a thin, honest pass-through to a Mineflayer
   bot (`mc-leaf`) that reads the world as structured data (blocks, entities,
   inventory — never pixels).
2. **A reflex safety layer** — 10 Hz, in-process, no LLM. A creeper fuse is
   1.5 s; no chat round-trip reacts in time. It preempts in-flight actions and
   mitigates (flee/surface/eat) on its own, and is never stoppable.
3. **A structural failure index** — approaches that failed 3+ times are
   *hard-blocked*: the actuator tools themselves refuse to execute them, with
   the prior failures named. Hermes has memory; it does not have a hard block.

An earlier iteration of this repo was a full second agent (its own
plan/act/observe loop, episodic memory, facts, and a skills store) behind six
coarse MCP tools. That was deleted deliberately: Hermes does all of it
natively and better (native tool calling, agent-curated memory with
cross-session recall, self-improving skills). Design spec for the original
system: [`docs/superpowers/specs/2026-08-18-mc-agent-design.md`](superpowers/specs/2026-08-18-mc-agent-design.md)
(its §2 four-process architecture and §5 six-tool surface are superseded by
this README; §4 reflex and §3's failure-index idea live on).

## Status

- The tool surface, reflex layer, failure index, and DB migration are
  implemented and unit-tested against fakes (including tests that drive the
  real registered MCP handlers end to end in-process).
- The leaf transport (concurrent JSON-RPC, abort preemption, reconnect
  backoff) keeps its full test suite. It now runs over the shared daemon's
  Unix socket by default (stdio private-process mode survives for one-off
  runs and keeps its fake-subprocess tests).
- **The tool surface has been driven by a live Hermes, manually.** A live
  Hermes session drove the tools over stdio MCP in a running world — found
  and mined a real block, hit and diagnosed a real craft failure — and
  `scripts/run_tool_surface_check.py` has been run against live
  infrastructure (its first run caught a real bug: models emitting
  namespaced ids like `minecraft:oak_log` that the leaf resolved to nothing;
  fixed in the leaf). Both were manual checkouts, not automated tests:
  nothing re-runs them.

## Layout

| Path | What it is |
|---|---|
| `mc-agent/` | Python: MCP tool surface, Reflex safety layer, failure index (SQLite), entrypoint |
| `mc-leaf/` | Node: thin Mineflayer executor — a long-lived daemon exposing dumb primitives (and chat events) over JSON-RPC on a Unix socket |
| `server/` | Paper 1.21.4 local dev server + setup script |
| `scripts/` | Throwaway spikes (e.g. the pathfinder-vs-1.21.4 validation spike) |

The Node leaf holds no state beyond the live game connection and makes no
decisions; everything judgment-shaped that remains on this side of the wall
(reflex triggers, failure signatures) is Python.

## The tools

**Actuators** — thin pass-throughs; each returns the leaf's honest result
verbatim (`arrived` can be false, `aborted` can be true, `crafted` is the real
inventory delta):

| Tool | Parameters |
|---|---|
| `move_to` | `x, y, z` (+ optional `approach`) |
| `mine` | `x, y, z` (+ optional `approach`) |
| `place` | `x, y, z, item` (+ optional `approach`) |
| `craft` | `item, count` (+ optional `approach`) |
| `eat` | (+ optional `approach`) |

**Perception:**

| Tool | Returns |
|---|---|
| `get_world_state` | the leaf's full payload, verbatim: position, health, food, air, physics, inventory, `nearby_entities`, `nearby_hostiles`, `notable_blocks` (counts within ~16 blocks) |
| `find_blocks` | `{blocks: [{name, position, distance}], unknown_names}` for `names` (string or list), optional `radius` (default 32, clamped 64) and `count` (default 16) |

**Safety/state:**

| Tool | Returns |
|---|---|
| `abort` | THE STOP BUTTON: cancels the bot's in-flight action (a running `move_to`/`mine` resolves promptly with `aborted: true`). Returns the leaf's honest `{aborted, was_active}`. Takes no `approach` label and is never gated on the failure index — a stop button that can be refused is not a stop button. |
| `get_status` | slim: `hp`, `hunger`, `position` (each `"unknown"` on a dead leaf) and `reflex_events` — what the safety layer did while Hermes wasn't looking. No goal/episode state: there are no goals here. |

**Failure index:**

| Tool | What it does |
|---|---|
| `record_failure(goal, approach, cause, evidence?)` | record one failed attempt; 3 records for the same pair = hard block |
| `explain_failure(goal, approach?)` | why it's discouraged, causes, times seen, hard-blocked or not |
| `is_blocked(goal, approach)` | the yes/no check |

Goals and approaches are free text; they are normalized to stable slugs via
one small LLM call (through the local OmniRoute gateway, cached persistently),
so "Mine at spawn Y11" and "mine at spawn y11" hit the same failure rows.

All tools return a readable structured error (never a raw exception) for
unknown tools, bad arguments, a dead leaf, or a dead gateway — Hermes always
gets something it can relay as a sentence.

### The structural hard block — and its honest limitation

Every actuator takes an optional `approach` label. When a call is labeled
with an approach that has 3+ recorded failures, the actuator **refuses to
execute** and returns `{executed: false, blocked: true, prior_failures:
[...]}` naming what happened before. The block is enforced in the tool, not
in the caller's judgment — `is_blocked` is advisory convenience, the refusal
is not.

**The guarantee is label-dependent.** An agent that never labels its
approach cannot be blocked; an unlabeled `move_to` is just a move. The tool
descriptions say this to the calling agent explicitly. We do not pretend the
index can stop an agent that won't tell it what it's doing — that honesty is
the trade for not putting a second planner in front of every action. Labeled
calls fail *closed*: if the normalization gateway is down, a labeled call is
refused with an error rather than silently executed unchecked.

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

**2. OmniRoute gateway** (local LLM router; used only for failure-signature
normalization):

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
release — the published npm build is years stale and does not work against
1.21.4.

**4. Python deps** (once). The project uses `uv`:

```bash
cd mc-agent && uv sync
```

Requires Python 3.12+ and `mcp>=2.0.0` (the 2.x `Server.add_request_handler`
API; the 1.x decorator API is incompatible).

## Running the MCP server

```bash
cd mc-agent
uv run python -m mc_agent     # or: uv run mc-agent
```

`mc_agent/__main__.py` constructs the real `LeafClient` in shared-daemon
mode: it connects to the mc-leaf daemon's Unix socket (`MC_LEAF_SOCKET`,
default `~/.mc-agent/leaf.sock`), spawning the daemon first — detached, so
it outlives this process — if nothing is listening; the daemon logs the one
bot (`mc_agent`) into the running Paper server. It then opens and **migrates** the
SQLite DB at `~/.mc-agent/memory.db` (the current migration drops the old
agent-era `episodes`/`facts`/`skills` tables and preserves `failures` and
`signature_cache` with their contents), starts the ReflexRunner, and serves
the tools over stdio. It speaks JSON-RPC on stdout, so **nothing else may
print to stdout** while it runs — logs go to stderr.

### Registering with Hermes

Hermes discovers MCP tools from the `mcp_servers` section of
`~/.hermes/config.yaml`. Add:

```yaml
mcp_servers:
  minecraft:
    command: uv
    args:
      - run
      - --directory
      - /home/deepak/code/mc-agent/mc-agent
      - python
      - -m
      - mc_agent
    # move_to/mine on real terrain can legitimately take up to 60s (the
    # actuators' own leaf timeout); leave Hermes' default 120s tool timeout.
```

Hermes spawns the process, discovers the twelve tools automatically, and can
then be asked in chat to play: it reads the world with
`get_world_state`/`find_blocks`, acts with the actuators (labeling an
`approach` when pursuing a goal that has failed before), cancels an in-flight
action with `abort` when the user says stop, records dead ends with
`record_failure`, and checks `get_status` for what the reflex layer did in
between.

## Minecraft chat: one bot that acts AND talks

Talking to Hermes **in Minecraft chat** goes through the same bot that does
the acting. There is no second `hermes` player and no separate chat relay any
more (`mc-leaf/chat_relay.mjs` is gone): `mc-leaf` is a **long-lived daemon**
on a Unix domain socket that many clients share, and chat is part of its
primitive surface.

```bash
cd mc-leaf && node index.mjs --socket ~/.mc-agent/leaf.sock
# env: MC_LEAF_SOCKET (socket path), MC_HOST (default 127.0.0.1),
#      MC_PORT (25565), MC_USERNAME (mc_agent)
```

**Who starts the daemon, and who owns it: nobody and everybody.** Both
clients — the mc-agent MCP server (`LeafClient`) and the Hermes minecraft
platform plugin (`hermes-plugin/minecraft/adapter.py`) — connect to the
socket and, if nothing is listening, spawn the daemon themselves (detached,
its own session, logs to `~/.mc-agent/leaf.log`). A spawn race is safe: the
daemon refuses to bind over a live socket, the loser exits, both clients
connect to the winner. The daemon deliberately **outlives its clients** —
closing the MCP server or restarting the Hermes gateway leaves the bot
online; the bot only leaves the server when the daemon dies (it exits
non-zero when the Minecraft connection drops, and each client then
reconnects/respawns with its own exponential backoff).

**Wire protocol** (newline-delimited JSON both ways; requests carry
per-connection ids):

```json
{"id":1,"method":"subscribe","params":{"events":["chat"]}}
{"id":2,"method":"say","params":{"message":"on it"}}
{"id":3,"method":"get_world_state","params":{}}
```

Responses are `{"id":N,"result":...}` / `{"id":N,"error":...}`. Pushes have
**no id** and always an `event` key:

```json
{"event":"ready","username":"mc_agent"}
{"event":"chat","username":"glitchxx0","message":"hermes get me wood","timestamp":1787164341.3}
```

`chat` events go only to connections that subscribed; the bot's own chat is
never echoed back, or the agent would talk to itself. The `say` primitive
flattens stray markdown, splits anything over 250 chars into separate chat
lines (the wire limit is 256), and rate-limits to one line per second (Paper
kicks clients that chat faster) — the LLM is separately prompted to keep
replies to one short plain sentence, so the splitter is a safety net.

The Hermes plugin (see `hermes-plugin/minecraft/README.md`) subscribes to
`chat`, applies a trigger-prefix gate (default `hermes` or `!` — players
still address the bot as "hermes" even though the player is `mc_agent`), and
sends replies as `say` requests.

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

This runs the reflex chaos test (the highest-scrutiny safety path), which
summons a creeper next to the bot, teleports it, fills terrain, and toggles
game rules via **RCON**, so the server must have RCON enabled (the setup
script does this) and `mcrcon` installed (`uv sync` covers it). Expect real
wall-clock time and world modification.

**mc-leaf (Node) tests:**

```bash
cd mc-leaf
node --test test/primitives.unit.test.mjs         # no server needed (includes say/chat splitting)
node --test test/primitives.integration.test.mjs  # needs the live Paper server
```

**Hermes minecraft platform plugin tests (stdlib-only, Hermes venv python):**

```bash
~/.hermes/hermes-agent/venv/bin/python -m unittest discover -s hermes-plugin/minecraft/tests -v
```

**End-to-end tool-surface check** — drives the real registered MCP handlers
against live infrastructure (spawn leaf → world state → find blocks → move →
mine → failure-index round trip → status):

```bash
cd mc-agent && uv run python scripts/run_tool_surface_check.py
```

It uses a throwaway database (never `~/.mc-agent/memory.db`) and needs the
Paper server + OmniRoute running. It has been run against live
infrastructure — its first run caught a real bug (namespaced ids like
`minecraft:oak_log` resolving to nothing in the leaf's registry lookup, since
fixed) — but it is a manual checkout: nothing runs it automatically.

## Known gaps

Honest list of what still isn't done or proven:

- **Live-driving is manual and unrepeated.** A live Hermes session has
  driven the tool surface over stdio MCP in a real world (mined a real
  block, hit a real craft failure), and `run_tool_surface_check.py` has been
  run against live infrastructure. But both are one-off manual checkouts —
  nothing re-runs them, so regressions in the live path surface only when a
  human plays again.
- **The spec §4 three-strikes auto-abort no longer exists.** The deleted
  Director used to mark an episode aborted and write a failure row after
  three firings of the same reflex trigger, with no LLM in the loop. Now a
  failure is recorded only when Hermes notices (via `get_status`) and calls
  `record_failure` — which is precisely the state §4 was written to prevent:
  a bot repeatedly saved by reflex at the same danger spot generates no
  failure record unless Hermes writes one.
- **The bot outlives its own safety layer.** Reflex runs in the MCP server
  process; the bot is owned by the shared leaf daemon, which deliberately
  survives its clients. Stop Hermes (or let it crash) and the bot stands in
  the world with no reflexes at all until an agent process is back. The dual
  is also true: two MCP server instances would run two reflex loops fighting
  over the one bot's `abort`.
- **The hard block is label-dependent** (see above). This is a documented
  design property, not an oversight — but it means the failure index only
  constrains an agent that cooperates by labeling.
- **Blocking by approach alone is goal-blind on actuators.** An actuator
  refusal triggers when the labeled approach is hard-blocked under *any*
  goal (the actuator has no goal context). `is_blocked(goal, approach)` is
  the precise pair-wise check.
- **No line-of-sight on the hostile trigger.** The pinned mineflayer has no
  reliable entity-LoS API, so the spec's "hostile within 4 + LoS" trigger
  fires on distance alone (deviation documented above `Reflex.check()`). It
  can waste a retreat on a mob behind a wall; it cannot miss one in the open.
- **The falling mitigation is still item-blind.** `place_block_underneath`
  calls `place` with `item: null`, which safely returns `placed: false` when
  nothing suitable is held — the bot detects the fall but usually cannot yet
  catch itself.
- **No last-safe-position tracking.** The flee target is computed as
  directly-away-from-the-threat when a threat position is known, else a
  vertical retreat (documented in `mc_agent/reflex.py`). The "HP < 6 → eat if
  available, else flee" half of that spec row IS implemented.
- **`craft()`'s positive path is unverified against a live server.** It
  reports the honest inventory delta (never the requested count); only the
  failure paths are covered by unit tests. Note `bot.craft(recipe, count,
  ...)`'s `count` is recipe *executions*, not output items — trust the delta
  in the result.
- **`REFLEX_TICK_HZ = 10` is a reasoned default, not a measured one**
  (transport measured at ~21k calls/s against an echo process; mineflayer's
  real per-call cost is unmeasured).
- **Reflex events are reported, not pushed.** Hermes only learns what the
  safety layer did when it calls `get_status`; there is no server-initiated
  notification.
