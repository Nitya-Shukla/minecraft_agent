"""Wire-protocol client for the mc-bot chat socket (Task 14's pinned protocol).

Read ``src/chat/server.ts`` for the authoritative shape. Newline-delimited
JSON, one-way push plus one fire-and-forget command -- no ids, no
correlation, no acknowledgement, no timeouts:

    Server -> client (push):
        {"event":"ready","username":"mc_agent"}
        {"event":"chat","username":"glitchxx0","message":"hermes get wood","timestamp":1787164341.3}
    Client -> server (fire-and-forget):
        {"type":"say","message":"on it"}

This module owns exactly the bytes-on-the-wire concern: opening the Unix
socket, decoding/encoding one line at a time, and surviving a malformed
line without raising out of the read loop. It knows nothing about trigger
prefixes, Hermes message types, or reconnection -- that's ``supervisor.py``
and ``platform.py``.
"""
from __future__ import annotations

import asyncio
import json
from typing import Any, AsyncIterator, Optional


def parse_server_line(line: str) -> Optional[dict]:
    """Parse one line from the server into a dict, or None if it isn't one.

    A malformed or non-object line (bad JSON, a bare list/string/number, or
    blank) is not an error here -- it is simply not an event, and the caller
    (the read loop) treats "no event" as "skip and keep reading".
    """
    stripped = line.strip()
    if not stripped:
        return None
    try:
        obj: Any = json.loads(stripped)
    except json.JSONDecodeError:
        return None
    return obj if isinstance(obj, dict) else None


def build_say_line(message: str) -> bytes:
    """Encode a `say` command as one newline-terminated JSON line."""
    return (json.dumps({"type": "say", "message": str(message)}, ensure_ascii=False) + "\n").encode("utf-8")


class ProtocolConnection:
    """One live connection to the chat socket.

    Construct via :meth:`open`, not directly -- the constructor takes an
    already-connected reader/writer pair.
    """

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        self._reader = reader
        self._writer = writer

    @classmethod
    async def open(cls, socket_path: str) -> "ProtocolConnection":
        reader, writer = await asyncio.open_unix_connection(socket_path, limit=1024 * 1024)
        return cls(reader, writer)

    async def events(self) -> AsyncIterator[dict]:
        """Yield parsed event dicts (``ready``, ``chat``, ...) as they
        arrive. A malformed line is skipped, never raised -- one bad push
        must not end the connection. The generator ends (StopAsyncIteration)
        on EOF or a read error; the caller (the supervisor) treats that as
        "connection lost, reconnect"."""
        while True:
            try:
                raw = await self._reader.readline()
            except (asyncio.IncompleteReadError, ValueError, OSError):
                return
            if not raw:
                return  # EOF: the peer closed the connection
            obj = parse_server_line(raw.decode("utf-8", errors="replace"))
            if obj is not None:
                yield obj

    def send_say(self, message: str) -> bool:
        """Write a `say` command and return True once the write is
        ACCEPTED locally -- there is no server acknowledgement to wait for
        (design spec §4). Returns False if the write cannot even be
        attempted (connection already closing/closed or broken)."""
        if self._writer.is_closing():
            return False
        try:
            self._writer.write(build_say_line(message))
        except (BrokenPipeError, ConnectionError, RuntimeError, OSError):
            return False
        return True

    async def close(self) -> None:
        if self._writer.is_closing():
            return
        try:
            self._writer.close()
            await self._writer.wait_closed()
        except (ConnectionError, OSError):
            pass
