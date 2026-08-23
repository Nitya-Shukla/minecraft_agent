# Hermes setup

[Hermes Agent](https://github.com/NousResearch/hermes-agent) is the brain.
This repo is its hands: an MCP server (`mc-bot`) and, optionally, an
in-game-chat platform plugin. Wiring up Hermes' own model/LLM connection is
Hermes' own setup — out of scope here.

Config lives in `~/.hermes/config.yaml`. Restart after every change:

```bash
hermes gateway restart
```

## 1. Register the Minecraft tools

Hermes spawns `mc-bot` itself, directly, as an MCP server subprocess — there
is no daemon to start beforehand and no socket to point at. Its lifetime
*is* this subprocess's lifetime (see the design spec, §3): stopping Hermes
stops mc-bot, and the bot leaves the world.

```yaml
mcp_servers:
  minecraft:
    command: node
    args: [--import, tsx, /path/to/mc-bot/src/main.ts]
    env:
      MC_HOST: 127.0.0.1
      MC_PORT: "25565"
      MC_USERNAME: mc_agent
```

Check Hermes sees all 10 tools:

```bash
hermes mcp test minecraft
```

## 2. Enable in-game chat (optional)

The MCP tools work without this — you can already drive the bot from a
terminal `hermes` session. This step adds talking to it from inside
Minecraft chat.

Install the plugin — a symlink keeps it tracking the repo:

```bash
ln -s /path/to/mc-bot/hermes-plugin/minecraft ~/.hermes/plugins/minecraft
```

Then in `~/.hermes/config.yaml`:

```yaml
plugins:
  enabled:
    - minecraft-platform

gateway:
  platforms:
    minecraft:
      enabled: true
      extra:
        socket_path: /tmp/mc-bot-chat.sock   # must match mc-bot's MC_CHAT_SOCKET
        trigger_prefixes: "hermes,!"
```

The plugin only *connects* to the chat socket mc-bot's own runtime opens
(`src/chat/server.ts`) — it never starts mc-bot itself. If `mc-bot`'s MCP
server isn't running (i.e. Hermes hasn't spawned it), there is no socket to
connect to yet.

And allowlist yourself in `~/.hermes/.env` — without this every message is
dropped as unauthorized:

```bash
MINECRAFT_ALLOWED_USERS=YourMinecraftName
```

Now type in game chat:

```
hermes what do you see?
hermes find oak logs and mine one
```

The trigger prefix is required. Without it, every word any player types
becomes an LLM turn.

### Security

`online-mode=false` means Minecraft usernames are **not authenticated**.
Anyone who can reach the server port can join under an allowlisted name and
command the agent — and through it, the tools on your machine. The allowlist
is spam control, not authentication. Keep the server on localhost.

## Talking to it without Minecraft

```bash
hermes            # terminal UI
```

Same agent, same tools. Discord/Telegram/Slack work too if you've set them
up in Hermes — that part is Hermes' own config, not this repo's.

## Turning it off

```bash
hermes gateway stop        # stops mc-bot too — it's Hermes' subprocess
./scripts/mc-stack.sh stop # Hermes and the Minecraft server
```

There is no separate "stop the bot" step: it does not outlive Hermes.

## Troubleshooting

**No reply in chat.** Check the prefix (`hermes ...`), then that your name
is in `MINECRAFT_ALLOWED_USERS`, then `journalctl --user -u hermes-gateway -f`.

**Replies are cut short or spammy.** The plugin tells the model to keep
answers to one short line, and mc-bot's `SayQueue` splits anything over 250
chars at 1 line/sec. Adjust the hint via `MINECRAFT_PLATFORM_HINT`.

**Tools missing.** `hermes mcp test minecraft` — if it can't connect, the
`mcp_servers` command/args path is wrong, or `npm install` hasn't been run
in the repo.

**Bot in the world but deaf.** The plugin isn't connected to the socket.
Check `socket_path` matches `MC_CHAT_SOCKET`, and restart the gateway.
