"""Connection supervisor: keeps one chat-socket connection alive.

This plugin only ever *connects* to a socket some other, already-running
process (mc-bot's own runtime, Task 15) owns -- it never spawns anything
(design spec §7; the old daemon-spawning adapter's category of complexity is
gone entirely, see the task-16 brief). What genuinely carries over from the
previous implementation is the jittered exponential backoff shape: a downed
Minecraft server must cost this process one bounded reconnect attempt per
backoff window, never a storm, in case something ever runs more than one
instance of this plugin against the same socket.
"""
from __future__ import annotations

import asyncio
import logging
import random
from typing import Awaitable, Callable, Optional

from .protocol import ProtocolConnection

logger = logging.getLogger(__name__)

DEFAULT_BACKOFF_BASE = 1.0
DEFAULT_BACKOFF_MAX = 30.0

EventHandler = Callable[[dict], Awaitable[None]]


def compute_backoff_delay(
    consecutive_failures: int,
    base: float = DEFAULT_BACKOFF_BASE,
    max_delay: float = DEFAULT_BACKOFF_MAX,
    jitter: Callable[[float, float], float] = random.uniform,
) -> float:
    """Jittered exponential backoff, 1s doubling to 30s by default.

    Jitter is applied BEFORE the cap, not after: capping first and then
    multiplying by an up-to-1.2x jitter factor would let the final delay
    overshoot ``max_delay`` on every attempt past the point where the raw
    exponential is already at the ceiling. Applying jitter first and
    capping last guarantees the return value never exceeds ``max_delay``,
    which is the actual guarantee this function exists to provide.
    """
    raw = base * (2 ** max(consecutive_failures - 1, 0))
    jittered = raw * jitter(0.8, 1.2)
    return min(jittered, max_delay)


class ConnectionSupervisor:
    """Owns one live :class:`ProtocolConnection` at a time and reconnects
    with backoff on loss. Forwards every parsed event dict to ``on_event``
    (a coroutine function); the caller (``platform.py``) decides what to do
    with `ready` vs `chat` events -- this class only tracks connection
    state and the bot's reported username (from `ready`) for callers that
    want it (e.g. a defensive own-echo check)."""

    def __init__(
        self,
        socket_path: str,
        on_event: EventHandler,
        *,
        backoff_base: float = DEFAULT_BACKOFF_BASE,
        backoff_max: float = DEFAULT_BACKOFF_MAX,
    ):
        self._socket_path = socket_path
        self._on_event = on_event
        self._backoff_base = backoff_base
        self._backoff_max = backoff_max

        self._connection: Optional[ProtocolConnection] = None
        self._username: Optional[str] = None
        self._task: Optional[asyncio.Task] = None
        self._stopping = False

    @property
    def is_connected(self) -> bool:
        return self._connection is not None

    @property
    def username(self) -> Optional[str]:
        return self._username

    async def start(self) -> None:
        self._stopping = False
        self._task = asyncio.create_task(self._supervise())

    async def stop(self) -> None:
        self._stopping = True
        task = self._task
        self._task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        conn = self._connection
        self._connection = None
        if conn is not None:
            await conn.close()

    def send_say(self, message: str) -> bool:
        """Fire-and-forget: write the `say` line if connected, otherwise
        fail immediately. Never waits for anything -- the protocol has no
        acknowledgement to wait for (design spec §4)."""
        if self._connection is None:
            return False
        return self._connection.send_say(message)

    # -- overridable in tests to skip the real socket entirely ------------

    async def _open_connection(self) -> ProtocolConnection:
        return await ProtocolConnection.open(self._socket_path)

    # -- supervision loop ---------------------------------------------------

    async def _supervise(self) -> None:
        consecutive_failures = 0
        while not self._stopping:
            try:
                connection = await self._open_connection()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                consecutive_failures += 1
                logger.warning("Minecraft chat: cannot reach chat socket: %s", e)
            else:
                consecutive_failures = 0
                self._connection = connection
                self._username = None
                try:
                    async for event in connection.events():
                        try:
                            await self._on_event(event)
                        except asyncio.CancelledError:
                            raise
                        except Exception as e:
                            logger.warning("Minecraft chat: error handling event: %s", e)
                        if event.get("event") == "ready":
                            username = event.get("username")
                            if isinstance(username, str) and username.strip():
                                self._username = username.strip()
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    logger.warning("Minecraft chat: connection error: %s", e)
                finally:
                    if self._connection is connection:
                        self._connection = None
                    await connection.close()
                if self._stopping:
                    break
                consecutive_failures += 1
                logger.warning("Minecraft chat: connection lost (failure #%d)", consecutive_failures)

            if self._stopping:
                break
            delay = compute_backoff_delay(consecutive_failures, self._backoff_base, self._backoff_max)
            logger.info("Minecraft chat: reconnecting in %.2fs", delay)
            await asyncio.sleep(delay)
