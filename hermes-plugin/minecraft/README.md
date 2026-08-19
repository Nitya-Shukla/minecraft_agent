# Hermes Minecraft platform plugin

Talk to Hermes from inside Minecraft chat. The plugin registers a
`minecraft` platform with the Hermes gateway: it spawns and supervises the
mc-leaf Node chat relay (`mc-leaf/chat_relay.mjs`), which joins the server as
its own player (default username `hermes`, separate from the acting bot
`mc_agent`) and bridges chat to newline-delimited JSON on stdio.

```
Minecraft server  <--MC protocol-->  chat_relay.mjs  <--JSON lines on stdio-->  adapter.py  <-->  Hermes gateway
```

- Inbound: a chat line beginning with a **trigger prefix** (default
  `hermes` or `!`) becomes a Hermes message from that player.
  `hermes get me wood` → agent turn with text `get me wood`.
- Outbound: the agent's reply is written as `{"type":"say","message":...}`;
  the relay flattens markdown, splits into ≤250-char chat lines, and
  rate-limits (1 line/s). The system prompt additionally instructs the model
  to answer in one short plain sentence (see `platform_hint` in
  `adapter.py`; override with `MINECRAFT_PLATFORM_HINT`).
- Supervision: the relay exits non-zero on disconnect; the adapter restarts
  it with exponential backoff + jitter (1s doubling to 30s), so a downed
  Minecraft server never causes a spawn storm.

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
        relay_script: /path/to/repo/mc-leaf/chat_relay.mjs
        host: 127.0.0.1
        port: 25565
        username: hermes
        trigger_prefixes: "hermes,!"   # "*" = respond to every message (noisy!)
```

Authorize players in `~/.hermes/.env` (the gateway default-denies unknown
users):

```bash
MINECRAFT_ALLOWED_USERS=your_player_name
# or, for a private single-player server only:
# MINECRAFT_ALLOW_ALL_USERS=true
```

Then restart the gateway. Every `extra` key can instead be set by env var:
`MINECRAFT_RELAY_SCRIPT`, `MINECRAFT_HOST`, `MINECRAFT_PORT`,
`MINECRAFT_USERNAME`, `MINECRAFT_TRIGGER_PREFIXES`, `MINECRAFT_NODE_BIN`
(env beats YAML). Setting `MINECRAFT_RELAY_SCRIPT` alone enables the
platform without a config.yaml block.

## Trigger prefix

Default: a message must start with `hermes` (word-boundary aware, any case,
optional `,`/`:` after it) or `!`. Everything else in chat is ignored —
otherwise every word every player types becomes an LLM turn. Set
`trigger_prefixes: "*"` to respond to everything; a bare prefix with nothing
after it (just `hermes`) is ignored.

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

The relay is faked by `tests/fake_relay.py`; no Minecraft server or gateway
is touched.

## Limitations

- One global chat: everything maps to a single group chat (`chat_id:
  minecraft`); there are no DMs or threads.
- No out-of-process cron delivery (`standalone_sender_fn`): `deliver=minecraft`
  cron jobs work only while the gateway (and its relay) is running.
- Text only — no media in Minecraft chat.
