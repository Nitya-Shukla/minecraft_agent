# mc-bot — Design Spec (TypeScript consolidation)

**Status:** approved design, supersedes `2026-08-18-mc-agent-design.md`
**Date:** 2026-08-23

## 1. Purpose

A Minecraft bot driven by [Hermes Agent](https://github.com/NousResearch/hermes-agent)
through MCP. Hermes is the only LLM in the system. This repository provides
the things Hermes cannot do from a chat loop:

1. **Hands and eyes** — a Mineflayer bot exposing honest primitives, reading
   the world as structured data (blocks, entities, inventory — never pixels).
2. **Reflexes** — an in-process safety loop with no LLM. A creeper fuse is
   1.5s; nothing that waits on a chat round-trip survives one.
3. **A voice** — in-game chat, so you can talk to the agent where it lives.

Everything requiring judgement belongs to Hermes: planning, memory, skills,
conversation. This repository holds none of it.

## 2. Why this replaces the previous design

The previous system (`2026-08-18-mc-agent-design.md`) split the work across
Python and Node, justified as "everything requiring judgement is Python —
planning, memory, failure tracking". That justification no longer holds:

- The Python planner was deleted when Hermes was correctly identified as a
  full agent framework rather than a chat frontend.
- The failure index — the last piece of Python judgement — is deleted by this
  spec (§7).

What remained was a pass-through: ~1,078 lines of socket transport, JSON-RPC
framing, request demultiplexing, backoff, liveness probing, pidfiles and
socket-ownership guards, none of which did anything about Minecraft. Every
serious bug in that layer — misrouted responses, a readline crash killing the
bot, a socket TOCTOU that could strand a daemon, a spawn race that could kick
the live bot — was a bridge bug.

Mineflayer is a Node library and MCP has a first-class TypeScript SDK.
Consolidating removes the bridge and the entire class of bugs with it.

## 3. Architecture

One process, spawned by Hermes over stdio:

```
Hermes  (the only LLM)
   │ MCP over stdio
   ▼
┌──────────────────────────────────────────┐
│  mc-bot   (single Node/TypeScript process)│
│                                          │
│   mcp/     tool surface, thin dispatch   │
│   reflex/  safety loop, no LLM           │
│   bot/     mineflayer, pathfinder,       │
│            primitives                    │
│   chat/    event socket ──────────────┐  │
└───────────────────────────────────────┼──┘
                                        ▼
                          hermes-plugin (Python, unchanged)
```

### Process model

**The bot's lifetime is the MCP server's lifetime.** Hermes spawns the
process, the process connects the bot, and when Hermes stops the bot leaves.

This is deliberate, and it is the opposite of the previous design, where a
daemon outlived its clients. That daemon required socket-ownership and inode
guards, a pidfile so a wedged instance could be killed, spawn-race handling,
and stale-connection recovery — all of which exist *only because* the bot
outlived its clients. Tying the two together deletes the category.

It also makes concurrent instances safe by construction: a second process's
bot fails to log in on the duplicate username, rather than two reflex loops
fighting over one body.

The cost, accepted: the bot does not persist between Hermes sessions.

### Module contracts

| Module | Responsibility | Depends on |
|---|---|---|
| `bot/` | Connect, expose primitives, report honestly | mineflayer, pathfinder |
| `reflex/` | Detect danger, preempt, mitigate | `bot/` directly |
| `mcp/` | Declare tools, validate arguments, dispatch | `bot/`, `reflex/` (status only) |
| `chat/` | Push chat events, accept `say` | `bot/` |

`bot/` knows nothing about MCP or Hermes. `mcp/` contains no Minecraft logic:
a `Vec3` in a tool handler means the split is wrong.

### File layout

```
src/
  bot/
    connect.ts      createBot, movements config, leaf penalty, think timeout
    names.ts        canonical block/item names
    perception.ts   worldState(), findBlocks(), notableBlocks()
    movement.ts     moveTo(), abort()
    mining.ts       mine() — approach, verify reach, dig, collect drop
    crafting.ts     craft() — table lookup, diagnostics, inventory delta
    consume.ts      eat(), place()
    types.ts        WorldState, BlockRef, MineResult, CraftResult…
  reflex/
    triggers.ts     pure predicates over WorldState
    mitigations.ts  flee / surface / eat / place-below
    runner.ts       event subscription, severity ordering, preemption
  mcp/
    tools/          one file per tool: schema + handler + types together
    server.ts       registration, stdio transport, error contract
  chat/
    server.ts       unix socket: chat events out, say in
```

No file should exceed ~200 lines. The previous `primitives.mjs` reached 778
and `adapter.py` 849; both were hard to hold in mind. Growth past that is a
signal the split is wrong, not a reason for a bigger file.

**Each tool is one object: Zod schema, handler, and types together.** The
handler's argument type is inferred from the schema, so a schema/dispatch
mismatch is a compile error. The previous system shipped two such bugs at
runtime: a tool called with an argument it did not declare, and three
environment variables that were documented, configured and passed but read by
nothing.

## 4. Data flow

**Tool call.** Hermes → stdio → `mcp/server.ts` validates against the schema
→ dispatches to a `bot/` function → typed result or structured error.

**Reflex preemption.** Mineflayer emits `health`/`entityMoved` → `reflex/`
evaluates a pure predicate → calls `bot.pathfinder.setGoal(null)` directly →
the in-flight `moveTo` promise rejects with `GoalChanged`, which `movement.ts`
converts to `{arrived: false, aborted: true}`.

The previous design achieved this with concurrent in-flight socket requests,
per-request demultiplexing and timeout budgets. In-process it is a function
call, and `REFLEX_STATE_TIMEOUT` ceases to exist.

**Chat.** Player types → mineflayer `chat` event → `chat/server.ts` pushes to
subscribers → Python plugin → Hermes → `say` back down the socket. One-way
push plus one fire-and-forget command: no ids, no correlation, no timeouts.

## 5. Error handling

Three tiers, in order of preference:

**Honest results, not errors.** A primitive that legitimately fails returns a
*result* saying so: `{arrived: false}`, `{mined: false, block: "air"}`,
`craft`'s `{reason, missing, crafting_table}`. This is the most valuable
lesson from the previous system. One merged error string —
`no_satisfiable_recipe_or_no_crafting_table_in_reach`, covering both "you lack
ingredients" and "there is no table nearby" — sent an agent into an hour-long
refusal loop, and was then written into its long-term memory as a false belief
about its own tools. Reporting `arrived: true` when the bot had not moved
would likewise have hidden the canopy problem entirely.

**Structured errors for caller mistakes.** Bad arguments, unknown ids, out of
reach: `{error: "..."}` with something actionable. Never an exception reaching
Hermes.

**Reconnect in-process on disconnection.** The process *is* the MCP server, so
exiting would kill Hermes' session. `connect.ts` reconnects with exponential
backoff; tools return `{error: "bot not connected, reconnecting"}` meanwhile.
The previous design exited and relied on a client to respawn it, which is what
made spawn races possible.

## 6. Testing

**Fake the data, not the library.** Three bugs shipped green in the previous
system because a stub encoded our assumption instead of the library's
behaviour:

- `craft` was tested against a hand-written `recipesFor`; it passed two code
  reviews and failed on first contact with a real server.
- `MC_HOST`/`MC_PORT`/`MC_USERNAME` passed because a *test fake* implemented
  the environment handling the real daemon lacked.
- A pathfinder fix had a passing test and was a complete no-op: the stub
  `Movements` agreed with the author rather than with pathfinder.

So: real `Movements`, real `AStar`, real `minecraft-data` registry; fake only
`blockAt()` as a hand-built voxel map. This is how the canopy tests became
trustworthy — real A* over a fake world, asserting that a bot starting on the
canopy can still reach the ground.

Three tiers:

1. **Pure unit** — triggers, name canonicalisation, craft diagnostics. No bot,
   no world. Possible because triggers are pure functions of `WorldState`.
2. **Real-library** — pathfinding, movements, recipes, schema/handler
   agreement. Real libraries, fake voxels.
3. **Live, opt-in** — RCON-driven against a real Paper server, gated behind an
   environment variable so they cannot run by accident and kick a live bot.

## 7. Deliberately removed

- **The failure index** (`memory/`, `signature.py`), and with it SQLite, the
  `record_failure` / `explain_failure` / `is_blocked` tools, and the
  OmniRoute dependency. It required a *second LLM* to normalise approach
  labels, and its guarantee could not fire unless the calling agent
  volunteered a label. Hermes has memory; it can remember what did not work.
- **The Python↔Node bridge** — transport, framing, demux, backoff, probes,
  pidfiles, ownership guards (§2).
- **The stdio transport** that existed alongside the socket. One way to do a
  thing.
- **The Director, planner and memory stores** — already deleted in the
  previous system; not resurrected here.

## 8. Carried over

Knowledge that cost live debugging to acquire, preserved with its reasoning:

- **Leaves are standable**, so pathfinder routes over the canopy and the bot
  lives on the roof — mining air, dropping items out of reach, timing out on
  paths. Fixed with an `exclusionAreasStep` penalty that must be **finite**:
  an infinite one strands a bot already on the canopy, because `maxDropDown`
  rejects the drop.
- **Pathfinder's default 5s think budget** was the real cause of repeated
  "Took to long to decide path to goal!" failures.
- **Mining collects the drop.** Mining a log and having a log are the same
  operation to any caller.
- **`craft` diagnostics** — which failure, the table's position and distance,
  and exactly which ingredients are short.
- **Namespaced and spaced ids** — `minecraft:oak_log`, `oak log` and
  `oak_log` all resolve; models emit all three.
- **`move_to` verifies proximity** rather than trusting pathfinder, which
  resolves successfully when no path exists.

## 9. Known gaps (carried forward honestly)

- **No line of sight.** The hostile trigger fires on distance alone; pinned
  mineflayer has no reliable entity LoS check. The bot will flee a creeper
  through a wall.
- **No persistent bot.** It leaves when Hermes stops (§3).
- **No structural hard block.** Removed with the failure index (§7); Hermes'
  own memory is the only thing that remembers a failed approach.

## 10. Non-goals

- Vision or pixel input.
- Any LLM call originating in this repository.
- Multi-bot coordination.
- Persisting agent memory, skills or conversation — all Hermes' job.
