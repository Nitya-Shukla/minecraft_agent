# Hermes setup

[Hermes Agent](https://github.com/NousResearch/hermes-agent) is the brain. This
repo is its hands. Two things to wire up:

1. the **MCP server** — gives Hermes the Minecraft tools
2. the **Minecraft platform plugin** — lets you talk to it in game chat

Config lives in `~/.hermes/config.yaml`. Restart after every change:

```bash
hermes gateway restart
```

## 1. Point Hermes at OmniRoute

```yaml
model:
  default: mc-agent          # the combo from docs/omniroute.md
  provider: custom
  base_url: http://localhost:20128/v1
  context_length: 131072
```

Verify with `hermes model` (needs a real terminal — it refuses pipes).

## 2. Register the Minecraft tools

```yaml
mcp_servers:
  minecraft:
    command: uv
    args: [run, --directory, /path/to/mc-agent/mc-agent, python, -m, mc_agent]
```

Check Hermes sees all 11 tools:

```bash
hermes mcp test minecraft
```

## 3. Enable in-game chat (optional)

Install the plugin — a symlink keeps it tracking the repo:

```bash
ln -s /path/to/mc-agent/hermes-plugin/minecraft ~/.hermes/plugins/minecraft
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
        socket_path: /home/you/.mc-agent/leaf.sock
        daemon_script: /path/to/mc-agent/mc-leaf/index.mjs
        host: 127.0.0.1
        port: 25565
        username: mc_agent
        trigger_prefixes: "hermes,!"
```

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

Same agent, same tools. Discord/Telegram/Slack work too if you've set them up
in Hermes — that part is Hermes' own config, not this repo's.

## Turning it off

```bash
hermes gateway stop        # just the agent
./scripts/mc-stack.sh stop # everything
```

Stopping Hermes leaves the bot in the world; the daemon owns it. Use the stack
script (or kill the `index.mjs --socket` process) to make it leave.

## Troubleshooting

**No reply in chat.** Check the prefix (`hermes ...`), then that your name is
in `MINECRAFT_ALLOWED_USERS`, then `journalctl --user -u hermes-gateway -f`.

**Replies are cut short or spammy.** The plugin tells the model to keep
answers to one short line, and the leaf splits anything over 250 chars at
1 line/sec. Adjust the hint via `MINECRAFT_PLATFORM_HINT`.

**Tools missing.** `hermes mcp test minecraft` — if it can't connect, the `uv
run --directory` path is wrong.

**Bot in the world but deaf.** The plugin isn't connected to the socket. Check
`socket_path` matches `MC_LEAF_SOCKET`, and restart the gateway.
