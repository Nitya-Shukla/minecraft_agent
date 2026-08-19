# Hermes Minecraft platform plugin

Talk to Hermes from inside Minecraft chat. The plugin registers a
`minecraft` platform with the Hermes gateway: it connects to the **shared
mc-leaf daemon** on its Unix socket. The daemon owns THE one Minecraft bot
(default username `mc_agent`), which both **acts** (driven by the mc-agent
MCP server, another client of the same socket) and **talks** (this adapter).
There is no separate relay player any more.

```
Minecraft server  <--MC protocol-->  mc-leaf daemon  <--JSON lines on ~/.mc-agent/leaf.sock-->  adapter.py  <-->  Hermes gateway
                                          ^
                                          |  (same socket, same bot)
                                    mc-agent MCP server (actuators, reflex)
```

- Inbound: the adapter sends `{"id":N,"method":"subscribe","params":
  {"events":["chat"]}}` once per connection; the daemon then pushes
  `{"event":"chat","username":...,"message":...,"timestamp":...}` lines.
  A chat line beginning with a **trigger prefix** (default `hermes` or `!`)
  becomes a Hermes message from that player. `hermes get me wood` → agent
  turn with text `get me wood`.
- Outbound: the agent's reply is sent as the daemon's `say` primitive
  (`{"id":N,"method":"say","params":{"message":...}}`); the daemon flattens
  markdown, splits into ≤250-char chat lines, and rate-limits (1 line/s);
  the `{"queued":N}` response means accepted, not delivered — a long reply
  is still being typed out after the send returns.
  The system prompt additionally instructs the model to answer in one short
  plain sentence (see `platform_hint` in `adapter.py`; override with
  `MINECRAFT_PLATFORM_HINT`).
- Supervision: the daemon exits non-zero when its bot disconnects; clients
  own reconnection. The adapter reconnects with exponential backoff + jitter
  (1s doubling to 30s), and — when `daemon_script` is configured — spawns
  the daemon (detached) if nothing is listening. A spawn race with mc-agent
  is safe: the daemon refuses to bind over a live socket, so both clients
  end up on the single winner. The daemon deliberately **outlives** the
  gateway; disconnecting never kills the bot.

## Install

Symlink this directory into the Hermes user-plugin directory:

```bash
mkdir -p ~/.hermes/plugins
ln -s /path/to/repo/hermes-plugin/minecraft ~/.hermes/plugins/minecraft
```

User plugins are opt-in. Enable it and configure the platform in
`~/.hermes/config.yaml`:

```yaml
plugins:
  enabled:
    - minecraft-platform      # the plugin.yaml "name" — NOT the directory name

gateway:
  platforms:
    minecraft:
      enabled: true
      extra:
        socket_path: ~/.mc-agent/leaf.sock          # the daemon's Unix socket
        daemon_script: /path/to/repo/mc-leaf/index.mjs  # enables spawn-if-absent
        host: 127.0.0.1            # used when spawning the daemon
        port: 25565                # used when spawning the daemon
        username: mc_agent         # the ONE bot's name (spawn env + echo guard)
        trigger_prefixes: "hermes,!"   # "*" = respond to every message (noisy!)
```

Omit `daemon_script` for connect-only mode: the adapter then waits (with
backoff) for someone else — normally the mc-agent MCP server — to bring the
daemon up.

Authorize players in `~/.hermes/.env` (the gateway default-denies unknown
users):

```bash
MINECRAFT_ALLOWED_USERS=your_player_name
# or, for a private single-player server only:
# MINECRAFT_ALLOW_ALL_USERS=true
```

Then restart the gateway. Every `extra` key can instead be set by env var:
`MINECRAFT_SOCKET_PATH` (or `MC_LEAF_SOCKET`, the same variable the daemon
and mc-agent honor), `MINECRAFT_DAEMON_SCRIPT`, `MINECRAFT_HOST`,
`MINECRAFT_PORT`, `MINECRAFT_USERNAME`, `MINECRAFT_TRIGGER_PREFIXES`,
`MINECRAFT_NODE_BIN` (env beats YAML). Setting `MC_LEAF_SOCKET` /
`MINECRAFT_SOCKET_PATH` alone enables the platform without a config.yaml
block.

## Trigger prefix

Default: a message must start with `hermes` (word-boundary aware, any case,
optional `,`/`:` after it) or `!`. Everything else in chat is ignored —
otherwise every word every player types becomes an LLM turn. Set
`trigger_prefixes: "*"` to respond to everything; a bare prefix with nothing
after it (just `hermes`) is ignored. (The trigger word is independent of the
bot's player name — players keep addressing the bot as `hermes` even though
it appears in-game as `mc_agent`.)

## Security: usernames are spoofable on offline-mode servers

On servers with `online-mode=false` (typical for the local dev server this
project targets), the Minecraft server performs **no Mojang authentication**:
anyone who can reach the port can join under **any** username, including one
on `MINECRAFT_ALLOWED_USERS`. Treat the allowlist as spam control, not
authentication — do not expose an offline-mode server beyond localhost/LAN
while this plugin can act on the host. `/update` from Minecraft chat is
disabled for the same reason. On `online-mode=true` servers usernames are
Mojang-authenticated and the allowlist is a real trust boundary.

## Tests

Stdlib-only (no pytest needed), run with the Hermes venv python:

```bash
cd /path/to/repo
~/.hermes/hermes-agent/venv/bin/python -m unittest discover -s hermes-plugin/minecraft/tests -v
```

The daemon is faked by `tests/fake_leaf_daemon.py` (the pinned socket
protocol, no Minecraft connection); no Minecraft server, real daemon, or
gateway is touched.

## Limitations

- One global chat: everything maps to a single group chat (`chat_id:
  minecraft`); there are no DMs or threads.
- No out-of-process cron delivery (`standalone_sender_fn`): `deliver=minecraft`
  cron jobs work only while the gateway (and its daemon connection) is running.
- Text only — no media in Minecraft chat.
- If the daemon is up but its bot has not (yet) joined the server, sends fail
  retryable until the daemon's `ready` event arrives on this connection.
