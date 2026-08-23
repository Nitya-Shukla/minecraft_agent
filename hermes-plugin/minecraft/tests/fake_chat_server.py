"""Fake mc-bot chat socket for adapter tests.

Speaks Task 14's actual pinned protocol (see ``src/chat/server.ts``): a Unix
domain socket that pushes newline-delimited JSON to every connected client
(``{"event":"ready",...}`` once per connection, then ``{"event":"chat",...}``
whenever told to) and accepts a fire-and-forget ``{"type":"say",...}`` line
back. Unlike the old mc-leaf daemon this fakes, there is:

* no request/response correlation (no ids, ever),
* no ``subscribe`` handshake (chat pushes are unconditional),
* no daemon-spawn lifecycle to simulate — this class runs in-process, in a
  thread, for the lifetime of one test.

Runs in a background thread using blocking sockets (the adapter under test
is the asyncio side; the fake only needs to be a correct, simple peer).
"""
from __future__ import annotations

import json
import socket
import threading
from pathlib import Path
from typing import Optional


class FakeChatServer:
    """A single-process, thread-based fake of the mc-bot chat socket."""

    def __init__(self, socket_path: str, username: str = "mc_agent"):
        self.socket_path = socket_path
        self.username = username
        self._server: Optional[socket.socket] = None
        self._accept_thread: Optional[threading.Thread] = None
        self._client_threads: list[threading.Thread] = []
        self._clients: list[socket.socket] = []
        self._lock = threading.Lock()
        self._say_lines: list[dict] = []
        self._stopping = False

    # -- lifecycle --------------------------------------------------------

    def start(self) -> None:
        Path(self.socket_path).unlink(missing_ok=True)
        self._server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._server.bind(self.socket_path)
        self._server.listen(8)
        self._accept_thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._accept_thread.start()

    def stop(self) -> None:
        """Stop accepting and drop every connected client (simulates the
        mc-bot process disappearing: sockets close, nothing more is sent)."""
        self._stopping = True
        with self._lock:
            clients = list(self._clients)
            self._clients.clear()
        for c in clients:
            # shutdown() (not just close()) forces the FIN immediately, even
            # though _client_loop's recv() on this same connection, running
            # in another thread, may still hold a reference to the fd --
            # without it, the peer's EOF can be arbitrarily delayed until
            # that blocked recv() happens to unblock on its own.
            try:
                c.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                c.close()
            except OSError:
                pass
        if self._server is not None:
            try:
                self._server.close()
            except OSError:
                pass
        Path(self.socket_path).unlink(missing_ok=True)

    # -- accept / per-client handling --------------------------------------

    def _accept_loop(self) -> None:
        while not self._stopping:
            try:
                conn, _ = self._server.accept()
            except OSError:
                return
            with self._lock:
                self._clients.append(conn)
            self._send(conn, {"event": "ready", "username": self.username})
            t = threading.Thread(target=self._client_loop, args=(conn,), daemon=True)
            t.start()
            self._client_threads.append(t)

    def _client_loop(self, conn: socket.socket) -> None:
        buf = b""
        try:
            while True:
                chunk = conn.recv(65536)
                if not chunk:
                    return
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    if not line.strip():
                        continue
                    try:
                        msg = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(msg, dict) and msg.get("type") == "say":
                        with self._lock:
                            self._say_lines.append(msg)
        except OSError:
            return

    # -- test-facing helpers ------------------------------------------------

    def _send(self, conn: socket.socket, obj: dict) -> None:
        data = (json.dumps(obj) + "\n").encode("utf-8")
        try:
            conn.sendall(data)
        except OSError:
            pass

    def broadcast(self, obj: dict) -> None:
        """Push a parsed event (e.g. a chat event) to every connected client."""
        with self._lock:
            clients = list(self._clients)
        for c in clients:
            self._send(c, obj)

    def broadcast_raw(self, line: str) -> None:
        """Push a raw (possibly malformed) line, exactly as given plus a
        trailing newline, to every connected client."""
        with self._lock:
            clients = list(self._clients)
        data = (line + "\n").encode("utf-8")
        for c in clients:
            try:
                c.sendall(data)
            except OSError:
                pass

    @property
    def say_lines(self) -> list[dict]:
        with self._lock:
            return list(self._say_lines)

    @property
    def client_count(self) -> int:
        with self._lock:
            return len(self._clients)
