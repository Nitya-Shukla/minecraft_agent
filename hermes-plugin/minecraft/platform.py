"""The Hermes platform adapter itself: MessageEvent construction and the
connect/send lifecycle. Owns none of the wire bytes (``protocol.py``),
reconnect timing (``supervisor.py``), trigger-prefix parsing
(``triggers.py``), or plugin-registration wiring (``registration.py``) --
just what a chat line means to Hermes and back.

Security note (also in README.md, not buried): on a Minecraft server
running with ``online-mode=false``, in-game usernames are NOT authenticated
by Mojang -- anyone who can reach the server port can join under any name,
including one on an allowlist. Treat any allowlist as spam control, not
authentication, and keep the server on localhost.
"""
from __future__ import annotations

import itertools
import os
import time
from datetime import datetime
from typing import Any, Dict, Optional

from gateway.platforms.base import BasePlatformAdapter, MessageEvent, MessageType, SendResult
from gateway.config import Platform

from .supervisor import DEFAULT_BACKOFF_BASE, DEFAULT_BACKOFF_MAX, ConnectionSupervisor
from .triggers import match_trigger, parse_trigger_prefixes

DEFAULT_SOCKET_PATH = "/tmp/mc-bot-chat.sock"  # matches src/runtime.ts's own default
DEFAULT_CHAT_ID = "minecraft"


def resolve_socket_path(extra: dict) -> str:
    raw = (
        os.getenv("MINECRAFT_SOCKET_PATH")
        or os.getenv("MC_CHAT_SOCKET")
        or str(extra.get("socket_path") or "")
        or DEFAULT_SOCKET_PATH
    ).strip()
    return os.path.expanduser(raw) if raw else ""


class MinecraftAdapter(BasePlatformAdapter):
    """Bridges Minecraft in-game chat to Hermes via the mc-bot chat socket."""

    # mc-bot's own SayQueue splits long replies into <=250-char chat lines.
    splits_long_messages: bool = True
    # Minecraft chat renders no markup.
    supports_code_blocks: bool = False

    def __init__(self, config, **kwargs):
        platform = Platform("minecraft")
        super().__init__(config=config, platform=platform)

        extra = getattr(config, "extra", {}) or {}
        self.socket_path = resolve_socket_path(extra)
        self.chat_id = os.getenv("MINECRAFT_CHAT_ID") or str(extra.get("chat_id", DEFAULT_CHAT_ID))

        raw_prefixes = os.getenv("MINECRAFT_TRIGGER_PREFIXES")
        if raw_prefixes is None:
            raw_prefixes = extra.get("trigger_prefixes")
        self.trigger_prefixes = parse_trigger_prefixes(raw_prefixes)

        backoff_base = os.getenv("MINECRAFT_BACKOFF_BASE") or extra.get("backoff_base", DEFAULT_BACKOFF_BASE)
        backoff_max = os.getenv("MINECRAFT_BACKOFF_MAX") or extra.get("backoff_max", DEFAULT_BACKOFF_MAX)
        try:
            backoff_base = float(backoff_base)
        except (TypeError, ValueError):
            backoff_base = DEFAULT_BACKOFF_BASE
        try:
            backoff_max = float(backoff_max)
        except (TypeError, ValueError):
            backoff_max = DEFAULT_BACKOFF_MAX

        self._supervisor = ConnectionSupervisor(
            self.socket_path, self._on_protocol_event,
            backoff_base=backoff_base, backoff_max=backoff_max,
        )
        self._msg_seq = itertools.count(1)

    @property
    def name(self) -> str:
        return "Minecraft"

    def _next_message_id(self) -> str:
        """Unique per message: wall-clock millisecond for humans reading
        logs, sequence number for uniqueness (two chat lines in the same
        millisecond must never share an id)."""
        return f"{int(time.time() * 1000)}-{next(self._msg_seq)}"

    # -- connection lifecycle ------------------------------------------------

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        if not self.socket_path:
            self._set_fatal_error(
                "config_missing",
                "MINECRAFT_SOCKET_PATH / MC_CHAT_SOCKET (or extra.socket_path) "
                "must point at the mc-bot chat socket",
                retryable=False,
            )
            return False
        if not self._acquire_platform_lock(
            "minecraft", self.socket_path, f"Minecraft chat socket at {self.socket_path}",
        ):
            return False
        await self._supervisor.start()
        self._mark_connected()
        return True

    async def disconnect(self) -> None:
        self._mark_disconnected()
        await self._supervisor.stop()
        self._release_platform_lock()

    # -- inbound: protocol events -> Hermes messages -------------------------

    async def _on_protocol_event(self, obj: dict) -> None:
        if obj.get("event") == "chat":
            await self._on_chat(obj)
        # "ready" (username tracking) is handled inside ConnectionSupervisor
        # itself; any other/unrecognized event is ignored -- there is no
        # error channel back to a fire-and-forget push (design spec §4).

    async def _on_chat(self, obj: dict) -> None:
        username = obj.get("username")
        message = obj.get("message")
        if not isinstance(username, str) or not username.strip():
            return
        if not isinstance(message, str) or not message.strip():
            return
        username = username.strip()

        # Defensive, not load-bearing: src/chat/server.ts already never
        # echoes the bot's own chat back over the socket (`onChat` returns
        # early when `username === bot.username`). This is redundant
        # insurance against the agent ever talking to itself, and is exact
        # (case-insensitive) so it cannot suppress a genuinely different
        # player whose name happens to share a prefix.
        bot_username = self._supervisor.username
        if bot_username and username.lower() == bot_username.lower():
            return

        text = match_trigger(message, self.trigger_prefixes)
        if text is None:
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

    # -- outbound -------------------------------------------------------------

    async def send(
        self,
        chat_id: str,
        content: str,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> SendResult:
        """Write a `say` line to the chat socket. There is no
        acknowledgement in this protocol (design spec §4) -- success means
        the write was accepted locally, not that anything was seen."""
        if not self._supervisor.is_connected:
            return SendResult(success=False, error="Not connected to the mc-bot chat socket", retryable=True)
        ok = self._supervisor.send_say(str(content))
        if not ok:
            return SendResult(success=False, error="Failed to write to the chat socket", retryable=True)
        return SendResult(success=True, message_id=self._next_message_id())

    async def send_typing(self, chat_id: str, metadata=None) -> None:
        """Minecraft chat has no typing indicator -- no-op."""
        return None

    async def get_chat_info(self, chat_id: str) -> Dict[str, Any]:
        return {"name": "Minecraft chat", "type": "group", "chat_id": chat_id or self.chat_id}
