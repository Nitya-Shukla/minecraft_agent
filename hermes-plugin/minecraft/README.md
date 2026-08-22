# Hermes Minecraft platform plugin

Talk to Hermes from inside Minecraft chat. The plugin registers a
`minecraft` platform with the Hermes gateway: it **connects to** the chat
socket that mc-bot's own runtime already opens (`src/chat/server.ts`,
started as part of `src/runtime.ts`'s bot lifecycle) -- it never starts,
spawns, or supervises mc-bot itself. mc-bot's lifetime is the MCP server's
lifetime; Hermes brings mc-bot up directly via `mcp_servers` config, and
this plugin just joins the socket mc-bot already owns.

```
Minecraft server  <--MC protocol-->  mc-bot (mineflayer)  <--JSON lines on the chat socket-->  this plugin  <-->  Hermes gateway
```

## Wire protocol

One-way push plus one fire-and-forget command -- no ids, no correlation, no
acknowledgement, no timeouts (see `src/chat/server.ts` for the authoritative
shape):

```
mc-bot -> plugin (push, newline-delimited JSON):
    {"event":"ready","username":"mc_agent"}
    {"event":"chat","username":"glitchxx0","message":"hermes get wood","timestamp":1787164341.3}

plugin -> mc-bot (fire-and-forget):
    {"type":"say","message":"on it"}
```

- **Inbound:** every `chat` push whose message starts with a **trigger
  prefix** (default `hermes` or `!`) becomes a Hermes message from that
  player. `hermes get me wood` -> agent turn with text `get me wood`.
  Everything else in chat is ignored -- otherwise every word every player
  types becomes an LLM turn.
- **Outbound:** the agent's reply is written as `{"type":"say",...}` and the
  call returns as soon as the write is accepted locally. There is nothing to
  wait for: mc-bot's own `SayQueue` (`src/chat/say.ts`) flattens markdown,
  splits replies into <=250-character chat lines, and paces them to one
  line per second on its side. The system prompt additionally instructs the
  model to answer in one short plain sentence (see `platform_hint` in
  `registration.py`; override with `MINECRAFT_PLATFORM_HINT`).
- **Own echo:** mc-bot's chat server never pushes the bot's own chat back
  over the socket (`onChat` returns early when `username === bot.username`
  -- see `src/chat/server.ts`), so this plugin does not need to guard
  against hearing itself. It does anyway, defensively and exactly
  (case-insensitive equality against the bot's own reported username from
  `ready`, never a prefix match) -- redundant insurance, not a requirement.
- **Reconnection:** this plugin only ever *connects*; it never spawns
  anything. If the socket is unreachable or drops, it reconnects with
  jittered exponential backoff (1s doubling to 30s) so a Minecraft-server
  outage costs one bounded retry per backoff window, never a reconnect
  storm.

## File layout

Split along its seams, none over ~200 lines:

- `protocol.py` -- the wire bytes: opening the socket, decoding/encoding one
  newline-delimited JSON line at a time, surviving a malformed line.
- `supervisor.py` -- `ConnectionSupervisor`: owns one live connection,
  reconnects with jittered exponential backoff on loss.
- `triggers.py` -- pure trigger-prefix parsing/matching, no I/O.
- `platform.py` -- `MinecraftAdapter(BasePlatformAdapter)`: turns protocol
  events into Hermes `MessageEvent`s and Hermes replies into `say` calls.
- `registration.py` -- the `register(ctx)` entry point and the small
  config-validation / env-seeding hooks Hermes calls into.
- `__init__.py` -- re-exports `register` for the plugin loader.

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
    - minecraft-platform      # the plugin.yaml "name" -- NOT the directory name

gateway:
  platforms:
    minecraft:
      enabled: true
      extra:
        socket_path: /tmp/mc-bot-chat.sock   # must match mc-bot's MC_CHAT_SOCKET
        trigger_prefixes: "hermes,!"         # "*" = respond to every message (noisy!)
```

Every `extra` key can instead be set by env var: `MINECRAFT_SOCKET_PATH`
(or `MC_CHAT_SOCKET`, the same variable mc-bot's own runtime honors),
`MINECRAFT_TRIGGER_PREFIXES`, `MINECRAFT_BACKOFF_BASE`,
`MINECRAFT_BACKOFF_MAX` (env beats YAML). Setting `MC_CHAT_SOCKET` /
`MINECRAFT_SOCKET_PATH` alone enables the platform without a config.yaml
block. mc-bot must already be running (started by Hermes itself via its
`mcp_servers` config, which spawns mc-bot as an MCP server subprocess) with
its chat socket bound to the same path -- this plugin does not start it.

Authorize players in `~/.hermes/.env` (the gateway default-denies unknown
users):

```bash
MINECRAFT_ALLOWED_USERS=your_player_name
# or, for a private single-player server only:
# MINECRAFT_ALLOW_ALL_USERS=true
```

Then restart the gateway.

## Trigger prefix

Default: a message must start with `hermes` (word-boundary aware, any case,
optional `,`/`:` after it) or `!`. Everything else in chat is ignored. Set
`trigger_prefixes: "*"` to respond to everything; a bare prefix with
nothing after it (just `hermes`) is ignored.

## Security: usernames are spoofable on offline-mode servers

**This is spam control, not authentication -- read this before exposing the
server beyond your own machine.**

On servers with `online-mode=false` (typical for a local dev server), the
Minecraft server performs **no Mojang authentication**: anyone who can
reach the port can join under **any** username, including one on
`MINECRAFT_ALLOWED_USERS`. Once connected, that player can chat to command
the agent -- and through the agent's tools, this machine. Treat the
allowlist as spam control against casual/accidental triggers, never as a
security boundary. Concretely:

- **Keep the Minecraft server on localhost.** Do not expose an
  offline-mode server's port beyond loopback/LAN while this plugin can act
  on the host.
- `/update` from Minecraft chat is disabled for the same reason
  (`allow_update_command=False` in `registration.py`).
- On `online-mode=true` servers usernames ARE Mojang-authenticated and the
  allowlist is a real trust boundary -- but that mode requires internet
  connectivity to Mojang's servers and is not the default this project
  targets.

## Tests

Stdlib-only (no pytest needed), run with the Hermes venv python:

```bash
cd /path/to/repo
~/.hermes/hermes-agent/venv/bin/python -m unittest discover -s hermes-plugin/minecraft/tests -v
```

mc-bot's chat socket is faked by `tests/fake_chat_server.py` (the pinned
protocol, over a real Unix domain socket in a short `tempfile.mkdtemp()`
directory -- no Minecraft server, real mc-bot, or gateway is touched). The
Hermes framework itself (`BasePlatformAdapter`, `MessageEvent`,
`SendResult`, the plugin loader) is the real one from `~/.hermes/hermes-agent`,
never a hand-rolled stand-in.

## Limitations

- One global chat: everything maps to a single group chat (`chat_id:
  minecraft`); there are no DMs or threads.
- No out-of-process cron delivery (`standalone_sender_fn`): `deliver=minecraft`
  cron jobs work only while the gateway (and its chat-socket connection) is
  running.
- Text only -- no media in Minecraft chat.
- If mc-bot's socket is not yet up (or is between bot reconnects on its own
  side), `send()` fails retryable until this plugin's supervisor reconnects.
