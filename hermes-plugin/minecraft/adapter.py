"""
Minecraft Platform Adapter for Hermes Agent.

A plugin-based gateway adapter that bridges Minecraft in-game chat to the
Hermes agent through the mc-leaf Node chat relay (``mc-leaf/chat_relay.mjs``).
Python cannot speak the Minecraft protocol, so the adapter spawns and
supervises the relay as a subprocess.  The relay joins the server as its own
player (default username ``hermes``) and speaks newline-delimited JSON:

Relay stdout (one JSON object per line)::

    {"type": "ready", "username": "hermes"}
    {"type": "chat", "username": "glitchxx0", "message": "hermes get me wood",
     "timestamp": 1787164341.3}
    {"type": "error", "message": "..."}

Relay stdin (one JSON object per line)::

    {"type": "say", "message": "on it"}

The relay never echoes its own messages, splits and rate-limits long replies
itself, and exits non-zero on disconnect so this adapter restarts it (with
exponential backoff + jitter — a downed Minecraft server must never cause a
spawn storm).

Configuration in config.yaml::

    gateway:
      platforms:
        minecraft:
          enabled: true
          extra:
            relay_script: /path/to/mc-leaf/chat_relay.mjs   # required
            host: 127.0.0.1          # Minecraft server host
            port: 25565              # Minecraft server port
            username: hermes         # relay player name
            trigger_prefixes: "hermes,!"   # "*" = respond to everything
            node_bin: node           # node executable
            backoff_base: 1.0        # relay restart backoff (seconds)
            backoff_max: 30.0

Or via environment variables (override config.yaml):
    MINECRAFT_RELAY_SCRIPT, MINECRAFT_HOST, MINECRAFT_PORT,
    MINECRAFT_USERNAME, MINECRAFT_TRIGGER_PREFIXES, MINECRAFT_NODE_BIN,
    MINECRAFT_ALLOWED_USERS, MINECRAFT_ALLOW_ALL_USERS,
    MINECRAFT_HOME_CHANNEL, MINECRAFT_PLATFORM_HINT

SECURITY NOTE: on servers running ``online-mode=false`` the in-game username
is NOT authenticated by Mojang — anyone who can reach the server port can
join under any name, including a name on the allowlist.  Treat
MINECRAFT_ALLOWED_USERS as spam control, not authentication, on offline-mode
servers.
"""

import asyncio
import json
import logging
import os
import random
import shutil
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

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 25565
DEFAULT_USERNAME = "hermes"
DEFAULT_CHAT_ID = "minecraft"
# Default trigger prefixes: a message must start with one of these to reach
# the LLM.  Without this gate every word any player types becomes an LLM turn.
DEFAULT_TRIGGER_PREFIXES = ("hermes", "!")
# Restart backoff for the relay subprocess (seconds).  Mirrors the values of
# mc_agent.leaf_client.LeafClient, which supervises the sibling mc-leaf
# process with the same requirements.
DEFAULT_BACKOFF_BASE = 1.0
DEFAULT_BACKOFF_MAX = 30.0
# A relay that survived this long before dying is treated as a fresh outage
# (backoff restarts from the base delay) rather than a continuation of a
# crash loop.
STABLE_UPTIME_SECONDS = 60.0

# LLM-side reply length constraint.  This is the PRIMARY mechanism keeping
# replies chat-sized; the relay's 250-char splitter is only the safety net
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


def _resolve_relay_script(extra: dict) -> str:
    return (os.getenv("MINECRAFT_RELAY_SCRIPT") or str(extra.get("relay_script", ""))).strip()


# ---------------------------------------------------------------------------
# Adapter
# ---------------------------------------------------------------------------

class MinecraftAdapter(BasePlatformAdapter):
    """Bridges Minecraft in-game chat to Hermes via the mc-leaf chat relay.

    Instantiated by the adapter_factory passed to register_platform().
    """

    # The relay splits long replies into <=250-char chat lines itself, so the
    # gateway must not pre-truncate.
    splits_long_messages: bool = True
    # Minecraft chat renders no markup.
    supports_code_blocks: bool = False

    def __init__(self, config, **kwargs):
        platform = Platform("minecraft")
        super().__init__(config=config, platform=platform)

        extra = getattr(config, "extra", {}) or {}

        # Relay launch settings (env vars override config.yaml)
        self.relay_script = _resolve_relay_script(extra)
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

        # Restart backoff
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

        # Runtime state
        self._proc: Optional[asyncio.subprocess.Process] = None
        self._supervisor_task: Optional[asyncio.Task] = None
        self._stderr_task: Optional[asyncio.Task] = None
        self._stopping = False
        self._relay_ready = False
        self._relay_username = self.username  # authoritative once "ready" arrives
        self._consecutive_failures = 0
        self._send_lock = asyncio.Lock()

    @property
    def name(self) -> str:
        return "Minecraft"

    # ── Connection lifecycle ──────────────────────────────────────────────

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        """Validate config and start the relay supervisor.

        Returns True as soon as supervision is running: the Minecraft server
        being down at gateway start is a normal condition — the supervisor
        keeps retrying with backoff, so we do not fail the whole platform for
        it.  Only unfixable configuration problems return False.
        """
        if not self.relay_script:
            logger.error("Minecraft: relay_script must be configured")
            self._set_fatal_error(
                "config_missing",
                "MINECRAFT_RELAY_SCRIPT (or extra.relay_script) must point at mc-leaf/chat_relay.mjs",
                retryable=False,
            )
            return False
        script = Path(os.path.expanduser(self.relay_script))
        if not script.is_file():
            logger.error("Minecraft: relay script not found: %s", script)
            self._set_fatal_error(
                "relay_missing",
                f"Relay script not found: {script}",
                retryable=False,
            )
            return False
        self.relay_script = str(script)
        if shutil.which(self.node_bin) is None:
            logger.error("Minecraft: node executable not found: %s", self.node_bin)
            self._set_fatal_error(
                "node_missing",
                f"Node.js executable not found: {self.node_bin}",
                retryable=False,
            )
            return False

        # Prevent two profiles from driving the same relay identity.
        if not self._acquire_platform_lock(
            "minecraft",
            f"{self.host}:{self.port}:{self.username}",
            f"Minecraft relay {self.username}@{self.host}:{self.port}",
        ):
            return False

        self._stopping = False
        self._consecutive_failures = 0
        self._supervisor_task = asyncio.create_task(self._supervise())
        self._mark_connected()
        logger.info(
            "Minecraft: relay supervisor started (%s -> %s:%s as %s, prefixes=%s)",
            self.relay_script, self.host, self.port, self.username,
            self.trigger_prefixes if self.trigger_prefixes is not None else "* (all messages)",
        )
        return True

    async def disconnect(self) -> None:
        """Stop the supervisor and terminate the relay."""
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

        await self._terminate_proc()
        self._release_platform_lock()
        self._relay_ready = False

    async def _terminate_proc(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None or proc.returncode is not None:
            return
        try:
            proc.terminate()
        except ProcessLookupError:
            return
        except Exception:
            pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=5.0)
        except (asyncio.TimeoutError, Exception):
            try:
                proc.kill()
            except Exception:
                pass

    # ── Relay supervision ────────────────────────────────────────────────

    def _relay_env(self) -> Dict[str, str]:
        env = dict(os.environ)
        env["MC_HOST"] = self.host
        env["MC_PORT"] = str(self.port)
        env["MC_USERNAME"] = self.username
        return env

    async def _supervise(self) -> None:
        """Spawn the relay; on exit, restart with exponential backoff + jitter.

        The backoff exists so a downed Minecraft server (the relay exits
        non-zero immediately on connection failure) costs one respawn per
        backoff window — never a spawn storm.  A relay that ran stably for
        ``STABLE_UPTIME_SECONDS`` resets the crash-loop counter.
        """
        while not self._stopping:
            started = time.monotonic()
            try:
                proc = await asyncio.create_subprocess_exec(
                    self.node_bin,
                    self.relay_script,
                    env=self._relay_env(),
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    limit=1024 * 1024,
                )
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error("Minecraft: failed to spawn relay: %s", e)
                self._consecutive_failures += 1
            else:
                self._proc = proc
                self._stderr_task = asyncio.create_task(self._drain_stderr(proc))
                logger.info("Minecraft: relay spawned (pid %s)", proc.pid)
                try:
                    await self._read_stdout(proc)
                finally:
                    self._relay_ready = False
                    if self._stderr_task:
                        self._stderr_task.cancel()
                        self._stderr_task = None
                rc = await proc.wait()
                if self._proc is proc:
                    self._proc = None
                if self._stopping:
                    break
                uptime = time.monotonic() - started
                if uptime >= STABLE_UPTIME_SECONDS:
                    # Fresh outage after a stable run — restart the ladder.
                    self._consecutive_failures = 1
                else:
                    self._consecutive_failures += 1
                logger.warning(
                    "Minecraft: relay exited rc=%s after %.1fs (failure #%d)",
                    rc, uptime, self._consecutive_failures,
                )

            if self._stopping:
                break
            delay = min(
                self._backoff_base * (2 ** max(self._consecutive_failures - 1, 0)),
                self._backoff_max,
            )
            delay *= random.uniform(0.8, 1.2)  # jitter
            logger.info("Minecraft: restarting relay in %.1fs", delay)
            try:
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                raise

    async def _drain_stderr(self, proc: asyncio.subprocess.Process) -> None:
        """Relay logs go to stderr — surface them at debug level."""
        if proc.stderr is None:
            return
        try:
            while True:
                line = await proc.stderr.readline()
                if not line:
                    break
                logger.debug("Minecraft relay: %s",
                             line.decode("utf-8", errors="replace").rstrip())
        except (asyncio.CancelledError, Exception):
            pass

    async def _read_stdout(self, proc: asyncio.subprocess.Process) -> None:
        """Read protocol lines until EOF; per-line failures never kill the loop."""
        if proc.stdout is None:
            return
        while True:
            try:
                raw = await proc.stdout.readline()
            except asyncio.CancelledError:
                raise
            except (ValueError, Exception) as e:
                # Oversized or undecodable line buffer — the stream state is
                # unreliable now; restart the relay rather than risk parsing
                # a partial line as a fresh message.
                logger.warning("Minecraft: relay stdout read error: %s — restarting relay", e)
                try:
                    proc.terminate()
                except Exception:
                    pass
                return
            if not raw:
                return  # EOF — relay died
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                await self._handle_relay_line(line)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning("Minecraft: error handling relay line: %s", e)

    # ── Inbound protocol handling ────────────────────────────────────────

    async def _handle_relay_line(self, line: str) -> None:
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            logger.debug("Minecraft: ignoring non-JSON relay line: %.120s", line)
            return
        if not isinstance(obj, dict):
            logger.debug("Minecraft: ignoring non-object relay line: %.120s", line)
            return

        msg_type = obj.get("type")
        if msg_type == "ready":
            username = obj.get("username")
            if isinstance(username, str) and username.strip():
                self._relay_username = username.strip()
            self._relay_ready = True
            self._consecutive_failures = 0  # joined the server — crash loop over
            logger.info("Minecraft: relay ready as %s", self._relay_username)
            return
        if msg_type == "chat":
            await self._on_chat(obj)
            return
        if msg_type == "error":
            logger.warning("Minecraft: relay error: %s", obj.get("message"))
            return
        logger.debug("Minecraft: unknown relay event type: %r", msg_type)

    async def _on_chat(self, obj: dict) -> None:
        username = obj.get("username")
        message = obj.get("message")
        if not isinstance(username, str) or not username.strip():
            return
        if not isinstance(message, str) or not message.strip():
            return
        username = username.strip()

        # The relay never echoes its own chat, but double-guard against loops.
        if username.lower() == self._relay_username.lower():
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
            message_id=str(int(time.time() * 1000)),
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
        """Send a reply into Minecraft chat via the relay.

        The relay flattens markdown, splits long messages into <=250-char
        chat lines, and rate-limits them — this side just hands over the
        whole message as one ``say`` command.
        """
        proc = self._proc
        if proc is None or proc.returncode is not None or proc.stdin is None:
            return SendResult(success=False, error="Relay not running", retryable=True)
        if not self._relay_ready:
            return SendResult(
                success=False, error="Relay not connected to the Minecraft server yet",
                retryable=True,
            )
        payload = json.dumps(
            {"type": "say", "message": str(content)}, ensure_ascii=False
        )
        try:
            async with self._send_lock:
                proc.stdin.write(payload.encode("utf-8") + b"\n")
                await proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError, RuntimeError, OSError) as e:
            return SendResult(success=False, error=str(e), retryable=True)
        return SendResult(success=True, message_id=str(int(time.time() * 1000)))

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
    """Node.js is the only hard dependency (no extra pip packages)."""
    return shutil.which(os.getenv("MINECRAFT_NODE_BIN", "node")) is not None


def validate_config(config) -> bool:
    """The relay script path must resolve to an existing file."""
    extra = getattr(config, "extra", {}) or {}
    script = _resolve_relay_script(extra)
    if not script:
        return False
    return Path(os.path.expanduser(script)).is_file()


def is_connected(config) -> bool:
    """Configured == relay script resolvable (env or config.yaml)."""
    return validate_config(config)


def _env_enablement() -> Optional[dict]:
    """Seed ``PlatformConfig.extra`` from env vars during gateway config load.

    Enables env-only setups: when MINECRAFT_RELAY_SCRIPT is set, the platform
    shows up in ``gateway status`` / ``get_connected_platforms()`` without a
    config.yaml block.  Returns None when not minimally configured.
    """
    script = os.getenv("MINECRAFT_RELAY_SCRIPT", "").strip()
    if not script:
        return None
    seed: dict = {"relay_script": script}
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
        required_env=["MINECRAFT_RELAY_SCRIPT"],
        install_hint=(
            "Requires Node.js and the mc-leaf chat relay "
            "(set MINECRAFT_RELAY_SCRIPT to mc-leaf/chat_relay.mjs)"
        ),
        env_enablement_fn=_env_enablement,
        cron_deliver_env_var="MINECRAFT_HOME_CHANNEL",
        # Auth env vars for the gateway's _is_user_authorized() integration.
        # NOTE: usernames on online-mode=false servers are unauthenticated —
        # these lists are spam control, not authentication.
        allowed_users_env="MINECRAFT_ALLOWED_USERS",
        allow_all_env="MINECRAFT_ALLOW_ALL_USERS",
        # Wire limit is 256; the relay splits at 250.  Informational — the
        # adapter sets splits_long_messages so the gateway never pre-truncates.
        max_message_length=250,
        emoji="⛏️",
        pii_safe=False,
        # In-game usernames are spoofable on offline-mode servers; do not let
        # chat trigger the /update command.
        allow_update_command=False,
        # LLM guidance: keep replies chat-sized (primary length control; the
        # relay's splitter is only the fallback).  Tunable without code
        # changes via MINECRAFT_PLATFORM_HINT.
        platform_hint=(os.getenv("MINECRAFT_PLATFORM_HINT") or DEFAULT_PLATFORM_HINT),
    )
