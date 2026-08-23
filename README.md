# mc-bot

A Minecraft bot you talk to in chat. [Hermes Agent](https://github.com/NousResearch/hermes-agent)
is the brain; this repo is its hands, eyes, and reflexes.

```
you (game chat) → Hermes → MCP tools → mc-bot → Minecraft
```

- **10 tools** — `move_to`, `mine`, `place`, `craft`, `eat`, `toss` (drop an
  item — the only way to give something to a nearby player), `abort` (the
  stop button — cancels an in-flight action), `get_world_state`,
  `find_blocks`, `get_status`
- **A reflex layer** — in-process, no LLM, reacting directly to mineflayer's
  own events. A creeper fuse is 1.5s; nothing that waits on a chat
  round-trip survives one
- **A voice** — in-game chat, so you can talk to the agent where it lives

Design notes: [the design spec](docs/superpowers/specs/2026-08-23-mc-bot-typescript-design.md).

## What you need

| | |
|---|---|
| Java 21+ | runs the Minecraft server |
| Node 22+ | runs the bot |
| Minecraft Java **1.21.4** | only if you want to watch it |

## Setup

```bash
git clone <repo> && cd minecraft_agent
npm install

# Minecraft server (downloads Paper, writes server.properties)
./server/setup_paper_server.sh

# Hermes -> docs/hermes.md (one-time, has its own short doc)
```

## Run it

```bash
./scripts/mc-stack.sh start
./scripts/mc-stack.sh status
```

This starts the Minecraft server and Hermes. **mc-bot is not started here**:
Hermes spawns it directly as an MCP server subprocess the moment it needs
it (`docs/hermes.md`'s `mcp_servers` config) — there is nothing else for
this script to manage.

Then join `localhost:25565` and type in chat:

```
hermes what do you see?
hermes find oak logs and mine one
```

No Minecraft client? Run `hermes` for a terminal chat with the same agent.

## Turn it off

```bash
./scripts/mc-stack.sh stop
```

Stops Hermes — which removes mc-bot from the world, see Known gaps — and
the Minecraft server. Paper is given `SIGTERM` and a bounded wait, never a
hard kill: killing it mid-chunk-save risks the world.

## Tests

```bash
npm test          # unit + real-library tests; no server needed
npm run typecheck
```

Live tests need a running Paper server and are opt-in, so they never run by
accident and never kick a bot someone else is using:

```bash
npm run test:live   # sets MC_LIVE=1; needs Paper + RCON (25575, password "test")
```

## Known gaps

- **No persistent bot.** The bot's lifetime is Hermes' MCP-subprocess
  lifetime (design spec §3): stopping Hermes removes it from the world.
  This is a deliberate reversal of the usual "daemon outlives its client"
  shape, not an oversight — read the design spec's §2 for why.
- **No line of sight.** The hostile reflex trigger fires on distance alone
  — the pinned mineflayer has no reliable entity LoS check — so the bot
  will flee a creeper through a wall.
- **No structural hard block on repeated failures.** The previous design's
  failure index (SQLite, `record_failure`/`explain_failure`/`is_blocked`,
  "three strikes") is gone (design spec §7). Hermes' own memory is the
  only thing that remembers an approach didn't work; nothing in this repo
  enforces that.
