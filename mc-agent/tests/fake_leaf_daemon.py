#!/usr/bin/env python3
"""Fake mc-leaf daemon for LeafClient socket-transport tests.

Speaks the pinned Unix-socket protocol without any Minecraft connection:

* newline-delimited JSON both ways; requests ``{"id", "method", "params"}``,
  responses ``{"id", "result"}`` / ``{"id", "error"}``.
* pushes have NO ``id`` and always an ``event`` key:
  ``{"event": "ready", "username": "mc_agent"}`` is sent to every fresh
  connection; ``{"event": "chat", ...}`` goes to connections that
  ``subscribe``\\ d to ``"chat"``.
* refuses to bind over a live socket (exits 1), removes a stale socket file,
  and keeps serving when a client disconnects -- the bot outlives clients.
* writes its pid to ``<socket_path>.pid`` on successful bind and removes it
  on clean exit (only if the pid inside is its own) -- the pinned mc-leaf
  contract that lets ANY client kill a daemon that is provably wedged.

Invocation matches what LeafClient spawns::

    python fake_leaf_daemon.py [<spawn-marker-file>] --socket <path>

A ``<spawn-marker-file>`` positional (optional) gets one line ``<pid>``
appended per daemon start, so tests can count spawns and kill leftovers.

Methods: ``echo`` (returns ``{"echo": params}``), ``slow`` (sleeps
``params["s"]``, default 5), ``boom`` (``os._exit(1)``), ``hang_hard``
(freezes the WHOLE daemon: no reply to anything on any connection, not even
``abort``), ``subscribe`` (``{"subscribed": events}``), ``emit_chat``
(pushes a chat event to every chat subscriber, then answers
``{"emitted": N}``), ``pid`` (``{"pid": <os.getpid()>}``), ``say``
(``{"queued": 1}``), ``abort`` (counts the call, ``{"aborted": true}``) and
``abort_count`` (``{"aborts": N}`` -- lets tests prove the liveness probe is
side-effect-free). There is deliberately NO ``ping`` method: unknown methods
answer an error envelope, which the liveness probe correctly treats as proof
of life -- exactly like the real daemon, which has no ping either.
"""
import atexit
import fcntl
import json
import os
import socket
import sys
import threading
import time

frozen = threading.Event()
subscribers_lock = threading.Lock()
chat_subscribers = []  # list of (conn, send_lock)
abort_calls = [0]


def send_line(conn, lock, obj):
    data = (json.dumps(obj) + "\n").encode("utf-8")
    try:
        with lock:
            conn.sendall(data)
    except OSError:
        pass


def handle_request(conn, lock, msg):
    if frozen.is_set():
        return  # genuinely unresponsive: answers NOTHING, not even a probe
    method = msg.get("method")
    params = msg.get("params") or {}
    rid = msg.get("id")
    if method == "hang_hard":
        frozen.set()
        return
    if method == "boom":
        os._exit(1)
    if method == "slow":
        time.sleep(params.get("s", 5))
        send_line(conn, lock, {"id": rid, "result": {"echo": params}})
        return
    if method == "echo":
        send_line(conn, lock, {"id": rid, "result": {"echo": params}})
        return
    if method == "pid":
        send_line(conn, lock, {"id": rid, "result": {"pid": os.getpid()}})
        return
    if method == "say":
        send_line(conn, lock, {"id": rid, "result": {"queued": 1}})
        return
    if method == "abort":
        abort_calls[0] += 1
        send_line(conn, lock, {"id": rid, "result": {"aborted": True}})
        return
    if method == "abort_count":
        send_line(conn, lock, {"id": rid, "result": {"aborts": abort_calls[0]}})
        return
    if method == "subscribe":
        events = params.get("events") or []
        if "chat" in events:
            with subscribers_lock:
                if all(c is not conn for c, _ in chat_subscribers):
                    chat_subscribers.append((conn, lock))
        send_line(conn, lock, {"id": rid, "result": {"subscribed": events}})
        return
    if method == "emit_chat":
        push = {
            "event": "chat",
            "username": params.get("username", "steve"),
            "message": params.get("message", "hello"),
            "timestamp": time.time(),
        }
        with subscribers_lock:
            targets = list(chat_subscribers)
        for c, l in targets:
            send_line(c, l, push)
        send_line(conn, lock, {"id": rid, "result": {"emitted": len(targets)}})
        return
    if method == "get_world_state":
        send_line(conn, lock, {"id": rid, "result": {"position": {"x": 0, "y": 64, "z": 0}}})
        return
    send_line(conn, lock, {"id": rid, "error": f"unknown_method: {method}"})


def serve_connection(conn):
    lock = threading.Lock()
    send_line(conn, lock, {"event": "ready", "username": "mc_agent"})
    buf = b""
    try:
        while True:
            chunk = conn.recv(65536)
            if not chunk:
                break
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                if not line.strip():
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                # Concurrent dispatch, like the real daemon: a fast request
                # (or abort probe) must never queue behind a slow one.
                threading.Thread(
                    target=handle_request, args=(conn, lock, msg), daemon=True
                ).start()
    except OSError:
        pass
    finally:
        with subscribers_lock:
            chat_subscribers[:] = [(c, l) for c, l in chat_subscribers if c is not conn]
        try:
            conn.close()
        except OSError:
            pass


def main() -> int:
    args = sys.argv[1:]
    sock_path = None
    marker = None
    i = 0
    while i < len(args):
        if args[i] == "--socket":
            sock_path = args[i + 1]
            i += 2
        else:
            marker = args[i]
            i += 1
    sock_path = sock_path or os.environ.get("MC_LEAF_SOCKET")
    if not sock_path:
        print("fake daemon: no socket path", file=sys.stderr)
        return 2

    if marker:
        with open(marker, "a", encoding="utf-8") as f:
            f.write(f"{os.getpid()}\n")

    # Single-owner guard (flock is released automatically on process death,
    # so a crashed daemon never wedges the next one): the loser of a spawn
    # race exits 1 without touching the winner's socket.
    lockf = open(sock_path + ".lock", "w")
    try:
        fcntl.flock(lockf, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return 1  # another daemon owns this socket: refuse to bind over it
    # Sole owner: a leftover socket FILE is necessarily stale. Remove it.
    try:
        os.unlink(sock_path)
    except FileNotFoundError:
        pass

    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(sock_path)
    server.listen(16)

    # The pinned pidfile contract: pid written on successful bind, removed on
    # clean exit only if the pid inside is still our own (never clobber a
    # successor's file). A SIGKILLed daemon leaves it behind on purpose --
    # the killer cleans it up.
    pid_path = sock_path + ".pid"
    with open(pid_path, "w", encoding="utf-8") as f:
        f.write(str(os.getpid()))

    def _remove_own_pidfile():
        try:
            with open(pid_path, encoding="utf-8") as f:
                if f.read().strip() == str(os.getpid()):
                    os.unlink(pid_path)
        except OSError:
            pass

    atexit.register(_remove_own_pidfile)
    while True:
        conn, _ = server.accept()
        threading.Thread(target=serve_connection, args=(conn,), daemon=True).start()


if __name__ == "__main__":
    sys.exit(main())
