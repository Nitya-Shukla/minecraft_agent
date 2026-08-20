"""
Minecraft Platform Adapter for Hermes Agent.

A plugin-based gateway adapter that bridges Minecraft in-game chat to the
Hermes agent through the **shared mc-leaf daemon** — a long-lived Node
process on a Unix domain socket that owns THE one Minecraft bot.  The same
bot both acts (driven by the mc-agent MCP server, another client on the same
socket) and talks (this adapter); there is no separate relay player any
more.

Wire protocol (newline-delimited JSON both ways):

Adapter -> daemon::

    {"id": N, "method": "subscribe", "params": {"events": ["chat"]}}
    {"id": N, "method": "say",       "params": {"message": "on it"}}

Daemon -> adapter::

    {"id": N, "result": ...} / {"id": N, "error": ...}       — responses
    {"event": "ready", "username": "mc_agent"}               — pushes have
    {"event": "chat", "username": "glitchxx0",                 no id and
     "message": "hermes get me wood", "timestamp": 1787164341.3}  always an
                                                               "event" key

The daemon never echoes the bot's own chat to subscribers, splits and
rate-limits long ``say`` replies itself, and **exits non-zero when the bot
disconnects** — clients own reconnection.  This adapter supervises its
*connection*: on loss it reconnects with exponential backoff + jitter, and
if nothing is listening it spawns the daemon itself (detached — the daemon
deliberately outlives every client; a spawn race with mc-agent is safe
because the daemon refuses to bind over a live socket, so both clients end
up on the single winner).

Configuration in config.yaml::

    gateway:
      platforms:
        minecraft:
          enabled: true
          extra:
            socket_path: ~/.mc-agent/leaf.sock     # daemon Unix socket
            daemon_script: /path/to/mc-leaf/index.mjs  # enables spawn-if-absent
            host: 127.0.0.1          # Minecraft server host (used when spawning)
            port: 25565              # Minecraft server port (used when spawning)
            username: mc_agent       # the ONE bot's player name (used when
                                     # spawning; also the own-echo guard)
            trigger_prefixes: "hermes,!"   # "*" = respond to everything
            node_bin: node           # node executable (used when spawning)
            backoff_base: 1.0        # reconnect backoff (seconds)
            backoff_max: 30.0
            connect_timeout: 10.0    # one connect attempt incl. daemon spawn

Or via environment variables (override config.yaml):
    MINECRAFT_SOCKET_PATH (or MC_LEAF_SOCKET, shared with the daemon and
    mc-agent), MINECRAFT_DAEMON_SCRIPT, MINECRAFT_HOST, MINECRAFT_PORT,
    MINECRAFT_USERNAME, MINECRAFT_TRIGGER_PREFIXES, MINECRAFT_NODE_BIN,
    MINECRAFT_ALLOWED_USERS, MINECRAFT_ALLOW_ALL_USERS,
    MINECRAFT_HOME_CHANNEL, MINECRAFT_PLATFORM_HINT

Without ``daemon_script`` the adapter is connect-only: it waits (with
backoff) for someone else — normally the mc-agent MCP server — to bring the
daemon up.

SECURITY NOTE: on servers running ``online-mode=false`` the in-game username
is NOT authenticated by Mojang — anyone who can reach the server port can
join under any name, including a name on the allowlist.  Treat
MINECRAFT_ALLOWED_USERS as spam control, not authentication, on offline-mode
servers.
"""

import asyncio
import itertools
import json
import logging
import os
import random
import shutil
import subprocess
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

from gateway.platforms.base import (
    BasePlatformAdapter,
    SendResult,
    MessageEvent,
    MessageType,
)
from gateway.config import Platform


# ---------------------------------------------------------------------------
# Defaults
# ---------------------------------------------------------------------------

DEFAULT_SOCKET_PATH = "~/.mc-agent/leaf.sock"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 25565
# The one shared bot's name (mc-leaf's own default). It acts AND talks.
DEFAULT_USERNAME = "mc_agent"
DEFAULT_CHAT_ID = "minecraft"
# Default trigger prefixes: a message must start with one of these to reach
# the LLM.  Without this gate every word any player types becomes an LLM turn.
DEFAULT_TRIGGER_PREFIXES = ("hermes", "!")
# Reconnect backoff (seconds).  Mirrors mc_agent.leaf_client.LeafClient,
# the sibling client of the same daemon with the same requirements.
DEFAULT_BACKOFF_BASE = 1.0
DEFAULT_BACKOFF_MAX = 30.0
# Bound on ONE connect attempt, including spawning the daemon and waiting
# for its socket to accept.  Attempts are then spaced by the backoff, so a
# downed Minecraft server (daemon exits immediately, socket never accepts)
# costs one bounded wait per backoff window — never a storm.
DEFAULT_CONNECT_TIMEOUT = 10.0
# A connection that survived this long before dropping is treated as a fresh
# outage (backoff restarts from the base delay) rather than a continuation
# of a crash loop.
STABLE_UPTIME_SECONDS = 60.0
# How long send() waits for the daemon to acknowledge a ``say``.
SAY_TIMEOUT_SECONDS = 10.0

# LLM-side reply length constraint.  This is the PRIMARY mechanism keeping
# replies chat-sized; the daemon's 250-char splitter is only the safety net
# for when the model overshoots.  Injected into the system prompt through the
# plugin system's ``platform_hint`` hook (see register() below); tunable via
# the MINECRAFT_PLATFORM_HINT env var without touching this file.
DEFAULT_PLATFORM_HINT = (
    "You are chatting inside Minecraft through the in-game chat. Chat renders "
    "plain unformatted text and each line is limited to 256 characters. Reply "
    "in ONE short plain-text sentence, aiming for under 200 characters. Never "
    "use markdown, code fences, bullet lists, headings, tables, or emoji — "
    "plain sentences only. Longer replies get split across several chat lines "
    "and read poorly, so keep it brief and conversational."
)

# Separators accepted (and stripped) between a word-style trigger prefix and
# the actual message: "hermes get wood", "hermes, get wood", "hermes: help".
_PREFIX_SEPARATORS = " ,:;!?-"


def parse_trigger_prefixes(raw: Any) -> Optional[List[str]]:
    """Normalize the trigger-prefix config value.

    Accepts a comma-separated string or a list of strings.  Returns:

    * ``None``  — prefix requirement disabled (raw was ``"*"`` or contained
      ``"*"``): every chat line is dispatched.
    * ``list``  — the prefixes to require (never empty; falls back to the
      defaults when the value is empty/blank/invalid).
    """
    if raw is None:
        return list(DEFAULT_TRIGGER_PREFIXES)
    if isinstance(raw, str):
        items = [p.strip() for p in raw.split(",")]
    elif isinstance(raw, (list, tuple)):
        items = [str(p).strip() for p in raw]
    else:
        return list(DEFAULT_TRIGGER_PREFIXES)
    items = [p for p in items if p]
    if any(p == "*" for p in items):
        return None
    if not items:
        return list(DEFAULT_TRIGGER_PREFIXES)
    return items


def match_trigger(text: str, prefixes: Optional[List[str]]) -> Optional[str]:
    """Return the message with its trigger prefix stripped, or None.

    ``prefixes=None`` means "no prefix required": any non-empty message is
    returned as-is (stripped).  Otherwise the message must start with one of
    the prefixes (case-insensitive).  Prefixes ending in a letter/digit
    (e.g. ``hermes``) additionally require a separator or end-of-string after
    the prefix, so ``hermesburg is nice`` does not trigger.  A message that
    is ONLY the prefix (``hermes``) yields None — there is nothing to answer.
    """
    if not isinstance(text, str):
        return None
    stripped = text.strip()
    if not stripped:
        return None
    if prefixes is None:
        return stripped
    lowered = stripped.lower()
    for prefix in prefixes:
        p = prefix.strip()
        if not p or not lowered.startswith(p.lower()):
            continue
        rest = stripped[len(p):]
        if p[-1].isalnum():
            # Word prefix: require a separator (or nothing) after it.
            if rest and rest[0] not in _PREFIX_SEPARATORS:
                continue
        rest = rest.lstrip(_PREFIX_SEPARATORS).strip()
        if rest:
            return rest
    return None


def _resolve_socket_path(extra: dict) -> str:
    raw = (
        os.getenv("MINECRAFT_SOCKET_PATH")
        or os.getenv("MC_LEAF_SOCKET")
        or str(extra.get("socket_path") or "")
        or DEFAULT_SOCKET_PATH
    ).strip()
    return os.path.expanduser(raw) if raw else ""


def _resolve_daemon_script(extra: dict) -> str:
    raw = (os.getenv("MINECRAFT_DAEMON_SCRIPT")
           or str(extra.get("daemon_script") or "")).strip()
    return os.path.expanduser(raw) if raw else ""


# ---------------------------------------------------------------------------
# Adapter
# ---------------------------------------------------------------------------

class MinecraftAdapter(BasePlatformAdapter):
    """Bridges Minecraft in-game chat to Hermes via the shared mc-leaf daemon.

    Instantiated by the adapter_factory passed to register_platform().
    """

    # The daemon's ``say`` splits long replies into <=250-char chat lines
    # itself, so the gateway must not pre-truncate.
    splits_long_messages: bool = True
    # Minecraft chat renders no markup.
    supports_code_blocks: bool = False

    def __init__(self, config, **kwargs):
        platform = Platform("minecraft")
        super().__init__(config=config, platform=platform)

        extra = getattr(config, "extra", {}) or {}

        # Daemon socket + optional spawn settings (env vars override config)
        self.socket_path = _resolve_socket_path(extra)
        self.daemon_script = _resolve_daemon_script(extra)
        self.node_bin = os.getenv("MINECRAFT_NODE_BIN") or str(extra.get("node_bin", "node"))
        self.host = os.getenv("MINECRAFT_HOST") or str(extra.get("host", DEFAULT_HOST))
        try:
            self.port = int(os.getenv("MINECRAFT_PORT") or extra.get("port", DEFAULT_PORT))
        except (TypeError, ValueError):
            self.port = DEFAULT_PORT
        self.username = os.getenv("MINECRAFT_USERNAME") or str(
            extra.get("username", DEFAULT_USERNAME)
        )
        self.chat_id = os.getenv("MINECRAFT_CHAT_ID") or str(
            extra.get("chat_id", DEFAULT_CHAT_ID)
        )

        # Trigger prefix gate (default: require "hermes" or "!")
        raw_prefixes = os.getenv("MINECRAFT_TRIGGER_PREFIXES")
        if raw_prefixes is None:
            raw_prefixes = extra.get("trigger_prefixes")
        self.trigger_prefixes = parse_trigger_prefixes(raw_prefixes)

        # Adapter-level allowlist (spam control; the gateway-level
        # MINECRAFT_ALLOWED_USERS check still applies afterwards).  Empty =
        # no adapter-level filtering.
        env_allowed = os.getenv("MINECRAFT_ALLOWED_USERS")
        if env_allowed is not None:
            allowed = [u.strip() for u in env_allowed.split(",")]
        else:
            allowed = extra.get("allowed_users", []) or []
        self._allowed_users_lower = {
            str(u).strip().lower() for u in allowed if str(u).strip()
        }

        # Reconnect backoff + per-attempt connect bound
        try:
            self._backoff_base = float(
                os.getenv("MINECRAFT_BACKOFF_BASE") or extra.get("backoff_base", DEFAULT_BACKOFF_BASE)
            )
        except (TypeError, ValueError):
            self._backoff_base = DEFAULT_BACKOFF_BASE
        try:
            self._backoff_max = float(
                os.getenv("MINECRAFT_BACKOFF_MAX") or extra.get("backoff_max", DEFAULT_BACKOFF_MAX)
            )
        except (TypeError, ValueError):
            self._backoff_max = DEFAULT_BACKOFF_MAX
        try:
            self._connect_timeout = float(
                extra.get("connect_timeout", DEFAULT_CONNECT_TIMEOUT)
            )
        except (TypeError, ValueError):
            self._connect_timeout = DEFAULT_CONNECT_TIMEOUT

        # Runtime state
        self._supervisor_task: Optional[asyncio.Task] = None
        self._writer: Optional[asyncio.StreamWriter] = None
        self._stopping = False
        self._daemon_ready = False
        self._daemon_username = self.username  # authoritative once "ready" arrives
        self._consecutive_failures = 0
        self._send_lock = asyncio.Lock()
        # Per-connection request ids and in-flight response futures.
        self._next_id = 1
        self._pending: Dict[int, asyncio.Future] = {}
        # message_id source: a millisecond timestamp ALONE collides for two
        # messages in the same millisecond (chat bursts do that), so a
        # process-lifetime sequence number is appended to keep ids unique.
        self._msg_seq = itertools.count(1)
        # Handle of a daemon WE spawned, kept only to reap it if it exits
        # (it is detached and shared: never killed by this adapter).
        self._spawned_daemon: Optional[subprocess.Popen] = None

    @property
    def name(self) -> str:
        return "Minecraft"

    def _next_message_id(self) -> str:
        """Unique per message: wall-clock millisecond for humans reading
        logs, sequence number for uniqueness (two chat lines in the same
        millisecond must never share an id)."""
        return f"{int(time.time() * 1000)}-{next(self._msg_seq)}"

    # ── Connection lifecycle ──────────────────────────────────────────────

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        """Validate config and start the connection supervisor.

        Returns True as soon as supervision is running: the daemon (or the
        Minecraft server behind it) being down at gateway start is a normal
        condition — the supervisor keeps retrying with backoff, so we do not
        fail the whole platform for it.  Only unfixable configuration
        problems return False.
        """
        if not self.socket_path:
            logger.error("Minecraft: socket_path must be configured")
            self._set_fatal_error(
                "config_missing",
                "MINECRAFT_SOCKET_PATH / MC_LEAF_SOCKET (or extra.socket_path) "
                "must point at the mc-leaf daemon's Unix socket",
                retryable=False,
            )
            return False
        if self.daemon_script:
            script = Path(self.daemon_script)
            if not script.is_file():
                logger.error("Minecraft: daemon script not found: %s", script)
                self._set_fatal_error(
                    "daemon_missing",
                    f"mc-leaf daemon script not found: {script}",
                    retryable=False,
                )
                return False
            self.daemon_script = str(script)
            if shutil.which(self.node_bin) is None:
                logger.error("Minecraft: node executable not found: %s", self.node_bin)
                self._set_fatal_error(
                    "node_missing",
                    f"Node.js executable not found: {self.node_bin}",
                    retryable=False,
                )
                return False

        # Prevent two gateway profiles from driving chat through the same
        # daemon socket at once.
        if not self._acquire_platform_lock(
            "minecraft",
            self.socket_path,
            f"Minecraft leaf daemon at {self.socket_path}",
        ):
            return False

        self._stopping = False
        self._consecutive_failures = 0
        self._supervisor_task = asyncio.create_task(self._supervise())
        self._mark_connected()
        logger.info(
            "Minecraft: daemon-connection supervisor started (socket %s, "
            "spawn %s, prefixes=%s)",
            self.socket_path,
            self.daemon_script or "disabled (connect-only)",
            self.trigger_prefixes if self.trigger_prefixes is not None else "* (all messages)",
        )
        return True

    async def disconnect(self) -> None:
        """Stop the supervisor and drop the connection.  The daemon is
        SHARED (mc-agent acts through the same bot) and deliberately
        outlives its clients — it is never killed here, not even when this
        adapter was the one that spawned it."""
        self._stopping = True
        self._mark_disconnected()

        task = self._supervisor_task
        self._supervisor_task = None
        if task and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

        self._close_writer()
        self._fail_pending(ConnectionError("adapter disconnecting"))
        self._release_platform_lock()
        self._daemon_ready = False

    def _close_writer(self) -> None:
        writer = self._writer
        self._writer = None
        if writer is None:
            return
        try:
            writer.close()
        except Exception:
            pass

    def _fail_pending(self, exc: Exception) -> None:
        pending = list(self._pending.values())
        self._pending.clear()
        for fut in pending:
            if not fut.done():
                fut.set_exception(exc)

    # ── Connection supervision ───────────────────────────────────────────

    async def _supervise(self) -> None:
        """Keep one connection to the daemon alive; on loss, reconnect with
        exponential backoff + jitter.

        The backoff exists so a downed Minecraft server (the daemon exits
        non-zero the moment its bot disconnects, and a freshly spawned one
        dies just as fast) costs one bounded connect attempt per backoff
        window — never a reconnect/spawn storm.  A connection that lived for
        ``STABLE_UPTIME_SECONDS`` resets the crash-loop counter.
        """
        while not self._stopping:
            started = time.monotonic()
            try:
                reader, writer = await self._open_connection()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning("Minecraft: cannot reach leaf daemon: %s", e)
                self._consecutive_failures += 1
            else:
                self._writer = writer
                logger.info("Minecraft: connected to leaf daemon at %s", self.socket_path)
                try:
                    await self._session(reader, writer)
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    logger.warning("Minecraft: daemon session error: %s", e)
                finally:
                    self._daemon_ready = False
                    if self._writer is writer:
                        self._writer = None
                    try:
                        writer.close()
                    except Exception:
                        pass
                    self._fail_pending(ConnectionError("daemon connection lost"))
                if self._stopping:
                    break
                uptime = time.monotonic() - started
                if uptime >= STABLE_UPTIME_SECONDS:
                    # Fresh outage after a stable run — restart the ladder.
                    self._consecutive_failures = 1
                else:
                    self._consecutive_failures += 1
                logger.warning(
                    "Minecraft: daemon connection lost after %.1fs (failure #%d)",
                    uptime, self._consecutive_failures,
                )

            if self._stopping:
                break
            delay = min(
                self._backoff_base * (2 ** max(self._consecutive_failures - 1, 0)),
                self._backoff_max,
            )
            delay *= random.uniform(0.8, 1.2)  # jitter
            logger.info("Minecraft: reconnecting to leaf daemon in %.1fs", delay)
            await asyncio.sleep(delay)

    async def _open_connection(self):
        """Connect to the daemon socket; if nothing is listening (socket file
        absent OR stale), spawn the daemon once and keep retrying the connect
        until ``connect_timeout``.

        A spawn race with another client (mc-agent) is safe: the daemon
        refuses to bind over a live socket, so "our" spawn losing simply
        means the retry loop connects to the winner.
        """
        deadline = time.monotonic() + self._connect_timeout
        spawned_this_attempt = False
        last_error: Optional[Exception] = None
        while True:
            try:
                return await asyncio.open_unix_connection(
                    self.socket_path, limit=1024 * 1024
                )
            except asyncio.CancelledError:
                raise
            except OSError as e:
                last_error = e
            if not spawned_this_attempt:
                spawned_this_attempt = True
                self._maybe_spawn_daemon()
            if time.monotonic() >= deadline:
                raise ConnectionError(
                    f"no daemon listening at {self.socket_path} within "
                    f"{self._connect_timeout:.1f}s: {last_error}"
                )
            await asyncio.sleep(0.05)

    def _maybe_spawn_daemon(self) -> None:
        """Spawn the shared daemon, detached, if spawning is configured.
        Its logs go to leaf.log next to the socket.  Never raises — a spawn
        failure just leaves the connect retry loop to time out."""
        # Reap a previously spawned daemon that has since exited (avoids
        # accumulating zombies across reconnect cycles).
        if self._spawned_daemon is not None:
            self._spawned_daemon.poll()
        if not self.daemon_script:
            return
        env = dict(os.environ)
        env["MC_HOST"] = self.host
        env["MC_PORT"] = str(self.port)
        env["MC_USERNAME"] = self.username
        sock = Path(self.socket_path)
        try:
            sock.parent.mkdir(parents=True, exist_ok=True)
            with open(sock.parent / "leaf.log", "ab") as log_file:
                self._spawned_daemon = subprocess.Popen(
                    [self.node_bin, self.daemon_script, "--socket", self.socket_path],
                    cwd=str(Path(self.daemon_script).parent),
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=log_file,
                    stderr=log_file,
                    start_new_session=True,  # must outlive this gateway
                )
            logger.info("Minecraft: spawned leaf daemon (pid %s)",
                        self._spawned_daemon.pid)
        except Exception as e:
            logger.error("Minecraft: failed to spawn leaf daemon: %s", e)

    async def _session(self, reader: asyncio.StreamReader,
                       writer: asyncio.StreamWriter) -> None:
        """Subscribe to chat, then read protocol lines until EOF;
        per-line failures never kill the loop."""
        # Fresh id space per connection (ids are per-connection by protocol).
        self._next_id = 1
        self._pending = {}
        subscribe_id = self._allocate_id()
        writer.write(json.dumps(
            {"id": subscribe_id, "method": "subscribe",
             "params": {"events": ["chat"]}}
        ).encode("utf-8") + b"\n")
        await writer.drain()

        while True:
            try:
                raw = await reader.readline()
            except asyncio.CancelledError:
                raise
            except (ValueError, Exception) as e:
                # Oversized or undecodable line buffer — the stream state is
                # unreliable now; reconnect rather than risk parsing a
                # partial line as a fresh message.
                logger.warning("Minecraft: daemon read error: %s — reconnecting", e)
                return
            if not raw:
                return  # EOF — daemon gone (bot disconnected) or closed us
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                await self._handle_daemon_line(line)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning("Minecraft: error handling daemon line: %s", e)

    def _allocate_id(self) -> int:
        rid = self._next_id
        self._next_id += 1
        return rid

    # ── Inbound protocol handling ────────────────────────────────────────

    async def _handle_daemon_line(self, line: str) -> None:
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            logger.debug("Minecraft: ignoring non-JSON daemon line: %.120s", line)
            return
        if not isinstance(obj, dict):
            logger.debug("Minecraft: ignoring non-object daemon line: %.120s", line)
            return

        # Pushes carry an "event" key and no id; anything with an id is a
        # response to one of our requests (say/subscribe).
        if "event" in obj:
            await self._handle_event(obj)
            return
        if "id" in obj:
            fut = self._pending.pop(obj["id"], None)
            if fut is not None and not fut.done():
                fut.set_result(obj)
            elif "error" in obj:
                # An unclaimed error (e.g. the fire-and-forget subscribe
                # being rejected) must at least be visible in the logs.
                logger.warning("Minecraft: daemon error response: %s", obj.get("error"))
            return
        logger.debug("Minecraft: unrecognized daemon line: %.120s", line)

    async def _handle_event(self, obj: dict) -> None:
        event = obj.get("event")
        if event == "ready":
            username = obj.get("username")
            if isinstance(username, str) and username.strip():
                self._daemon_username = username.strip()
            self._daemon_ready = True
            self._consecutive_failures = 0  # bot is in the server — crash loop over
            logger.info("Minecraft: leaf daemon ready, bot is %s", self._daemon_username)
            return
        if event == "chat":
            await self._on_chat(obj)
            return
        logger.debug("Minecraft: unknown daemon event: %r", event)

    async def _on_chat(self, obj: dict) -> None:
        username = obj.get("username")
        message = obj.get("message")
        if not isinstance(username, str) or not username.strip():
            return
        if not isinstance(message, str) or not message.strip():
            return
        username = username.strip()

        # The daemon never echoes the bot's own chat, but double-guard
        # against loops — the agent must not talk to itself.
        if username.lower() == self._daemon_username.lower():
            return

        # Trigger prefix gate — without it every word every player types
        # becomes an LLM turn.
        text = match_trigger(message, self.trigger_prefixes)
        if text is None:
            return

        # Adapter-level allowlist (case-insensitive).  NOTE: on
        # online-mode=false servers usernames are unauthenticated and
        # trivially spoofable — treat this as spam control, not auth.
        if self._allowed_users_lower and username.lower() not in self._allowed_users_lower:
            logger.debug("Minecraft: ignoring message from unlisted player %s", username)
            return

        ts = obj.get("timestamp")
        try:
            timestamp = datetime.fromtimestamp(float(ts))
        except (TypeError, ValueError, OSError, OverflowError):
            timestamp = datetime.now()

        source = self.build_source(
            chat_id=self.chat_id,
            chat_name="Minecraft chat",
            chat_type="group",
            user_id=username,
            user_name=username,
        )
        event = MessageEvent(
            text=text,
            message_type=MessageType.TEXT,
            source=source,
            message_id=self._next_message_id(),
            timestamp=timestamp,
        )
        await self.handle_message(event)

    # ── Sending ──────────────────────────────────────────────────────────

    async def send(
        self,
        chat_id: str,
        content: str,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> SendResult:
        """Send a reply into Minecraft chat via the daemon's ``say``
        primitive.

        The daemon flattens markdown, splits long messages into <=250-char
        chat lines, and rate-limits them — this side just hands over the
        whole message as one ``say`` request and waits for its response.

        The response is ``{"queued": <lineCount>}`` and arrives as soon as
        the lines are QUEUED: at one chat line per second a long reply is
        still being typed out well after send() returns.  Success here means
        accepted, not seen.
        """
        writer = self._writer
        if writer is None:
            return SendResult(success=False, error="Not connected to the leaf daemon",
                              retryable=True)
        if not self._daemon_ready:
            return SendResult(
                success=False, error="Leaf daemon not connected to the Minecraft server yet",
                retryable=True,
            )
        rid = self._allocate_id()
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        payload = json.dumps(
            {"id": rid, "method": "say", "params": {"message": str(content)}},
            ensure_ascii=False,
        )
        try:
            async with self._send_lock:
                writer.write(payload.encode("utf-8") + b"\n")
                await writer.drain()
            response = await asyncio.wait_for(fut, timeout=SAY_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            return SendResult(success=False, error="say timed out", retryable=True)
        except (BrokenPipeError, ConnectionError, RuntimeError, OSError) as e:
            return SendResult(success=False, error=str(e), retryable=True)
        finally:
            self._pending.pop(rid, None)
        if "error" in response:
            return SendResult(success=False, error=str(response["error"]), retryable=True)
        return SendResult(success=True, message_id=self._next_message_id())

    async def send_typing(self, chat_id: str, metadata=None) -> None:
        """Minecraft chat has no typing indicator — no-op."""
        return None

    async def get_chat_info(self, chat_id: str) -> Dict[str, Any]:
        return {
            "name": "Minecraft chat",
            "type": "group",
            "chat_id": chat_id or self.chat_id,
        }


# ---------------------------------------------------------------------------
# Plugin registration hooks
# ---------------------------------------------------------------------------

def check_requirements() -> bool:
    """Connecting to the daemon socket needs only the stdlib.  (Node.js is
    needed only to SPAWN the daemon, which is optional and validated in
    connect() when daemon_script is configured.)"""
    return True


def validate_config(config) -> bool:
    """A socket path must resolve (it has a default, so this only fails when
    explicitly blanked); a configured daemon script must exist."""
    extra = getattr(config, "extra", {}) or {}
    if not _resolve_socket_path(extra):
        return False
    script = _resolve_daemon_script(extra)
    if script and not Path(script).is_file():
        return False
    return True


def is_connected(config) -> bool:
    """Configured == socket path resolvable (env or config.yaml)."""
    return validate_config(config)


def _env_enablement() -> Optional[dict]:
    """Seed ``PlatformConfig.extra`` from env vars during gateway config load.

    Enables env-only setups: when MC_LEAF_SOCKET / MINECRAFT_SOCKET_PATH is
    set, the platform shows up in ``gateway status`` /
    ``get_connected_platforms()`` without a config.yaml block.  Returns None
    when not minimally configured.
    """
    sock = (os.getenv("MINECRAFT_SOCKET_PATH") or os.getenv("MC_LEAF_SOCKET") or "").strip()
    if not sock:
        return None
    seed: dict = {"socket_path": sock}
    if os.getenv("MINECRAFT_DAEMON_SCRIPT"):
        seed["daemon_script"] = os.getenv("MINECRAFT_DAEMON_SCRIPT")
    if os.getenv("MINECRAFT_HOST"):
        seed["host"] = os.getenv("MINECRAFT_HOST")
    port = os.getenv("MINECRAFT_PORT", "").strip()
    if port:
        try:
            seed["port"] = int(port)
        except ValueError:
            pass
    if os.getenv("MINECRAFT_USERNAME"):
        seed["username"] = os.getenv("MINECRAFT_USERNAME")
    if os.getenv("MINECRAFT_TRIGGER_PREFIXES") is not None:
        seed["trigger_prefixes"] = os.getenv("MINECRAFT_TRIGGER_PREFIXES")
    if os.getenv("MINECRAFT_NODE_BIN"):
        seed["node_bin"] = os.getenv("MINECRAFT_NODE_BIN")
    # Home channel for cron / notification delivery.  There is only one chat
    # in Minecraft; default to the fixed chat id.
    home = os.getenv("MINECRAFT_HOME_CHANNEL") or DEFAULT_CHAT_ID
    seed["home_channel"] = {"chat_id": home, "name": "Minecraft chat"}
    return seed


def register(ctx):
    """Plugin entry point: called by the Hermes plugin system."""
    ctx.register_platform(
        name="minecraft",
        label="Minecraft",
        adapter_factory=lambda cfg: MinecraftAdapter(cfg),
        check_fn=check_requirements,
        validate_config=validate_config,
        is_connected=is_connected,
        # The socket path has a sane default (~/.mc-agent/leaf.sock, shared
        # with mc-agent and the daemon itself): nothing is hard-required.
        required_env=[],
        install_hint=(
            "Requires the mc-leaf daemon (shared with mc-agent) on its Unix "
            "socket — set MC_LEAF_SOCKET / extra.socket_path, and "
            "extra.daemon_script to mc-leaf/index.mjs to let the adapter "
            "spawn it (needs Node.js)"
        ),
        env_enablement_fn=_env_enablement,
        cron_deliver_env_var="MINECRAFT_HOME_CHANNEL",
        # Auth env vars for the gateway's _is_user_authorized() integration.
        # NOTE: usernames on online-mode=false servers are unauthenticated —
        # these lists are spam control, not authentication.
        allowed_users_env="MINECRAFT_ALLOWED_USERS",
        allow_all_env="MINECRAFT_ALLOW_ALL_USERS",
        # Wire limit is 256; the daemon's say splits at 250.  Informational —
        # the adapter sets splits_long_messages so the gateway never
        # pre-truncates.
        max_message_length=250,
        emoji="⛏️",
        pii_safe=False,
        # In-game usernames are spoofable on offline-mode servers; do not let
        # chat trigger the /update command.
        allow_update_command=False,
        # LLM guidance: keep replies chat-sized (primary length control; the
        # daemon's splitter is only the fallback).  Tunable without code
        # changes via MINECRAFT_PLATFORM_HINT.
        platform_hint=(os.getenv("MINECRAFT_PLATFORM_HINT") or DEFAULT_PLATFORM_HINT),
    )
