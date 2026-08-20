# mc-agent

A Minecraft bot you talk to in chat. [Hermes Agent](https://github.com/NousResearch/hermes-agent)
is the brain; this repo is its hands, eyes, and reflexes.

```
you (game chat) → Hermes → MCP tools → mc-leaf → Minecraft
```

- **11 tools** — `move_to`, `mine`, `place`, `craft`, `eat`, `get_world_state`,
  `find_blocks`, `get_status`, and three for the failure index
- **A reflex layer** — 10 Hz, no LLM. A creeper fuse is 1.5s; nothing that
  waits on a chat round-trip survives one
- **A failure index** — an approach that failed 3 times is refused by the
  tools themselves, not merely discouraged

Design notes: [docs/architecture.md](docs/architecture.md).

## What you need

| | |
|---|---|
| Java 21+ | runs the Minecraft server |
| Node 20+ | runs the bot |
| [uv](https://docs.astral.sh/uv/) | runs the Python side |
| Minecraft Java **1.21.4** | only if you want to watch it |

## Setup

```bash
git clone <repo> && cd mc-agent

# 1. Minecraft server (downloads Paper, writes server.properties)
./server/setup_paper_server.sh

# 2. dependencies
cd mc-leaf && npm install && cd ..
cd mc-agent && uv sync && cd ..

# 3. the LLM gateway  -> docs/omniroute.md
# 4. the agent        -> docs/hermes.md
```

Steps 3 and 4 are one-time and have their own short docs. Do them in order —
Hermes needs OmniRoute running before it can think.

## Run it

```bash
./scripts/mc-stack.sh start
./scripts/mc-stack.sh status
```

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

Stops the agent, removes the bot from the world, stops the gateway and the
Minecraft server. Individual pieces:

```bash
hermes gateway stop                  # agent only — bot stays in the world
kill $(pgrep -f "index.mjs --socket") # bot leaves, everything else stays
omniroute stop                       # LLM gateway
```

The bot is owned by a daemon that outlives whatever started it, so quitting
Hermes does **not** remove it from the world. That's deliberate: it stays
connected so you can talk to it any time.

## Tests

```bash
cd mc-agent && uv run pytest -q          # 152 tests
cd mc-leaf  && node --test test/*.test.mjs   # 83 tests
```

Live tests need a running server and are opt-in:

```bash
cd mc-agent && uv run pytest -m integration   # needs Paper + RCON
MC_LEAF_INTEGRATION=1 node --test test/primitives.integration.test.mjs
```

Careful: the Node integration tests connect their own bot, which kicks the
running one.

## Known gaps

- **No line of sight.** The hostile reflex fires on distance alone — the
  pinned mineflayer has no reliable entity LoS check, so the bot will flee a
  creeper through a wall.
- **Reflex ticks at 10 Hz**, not the 20 in the spec. Transport handles far
  more; mineflayer's cost during pathfinding is the unmeasured part.
- **The hard block needs a label.** Tools refuse a hard-blocked `approach`,
  but only when the caller names one. An unlabelled call is never blocked.
- **Reflex events are pull-only.** Hermes learns the bot spent a minute
  fleeing only when it calls `get_status`.
