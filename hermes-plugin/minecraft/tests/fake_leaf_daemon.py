#!/usr/bin/env python3
"""Fake mc-leaf daemon for adapter tests.

Speaks the pinned mc-leaf Unix-socket protocol (newline-delimited JSON,
requests ``{"id","method","params"}`` answered by ``{"id","result"}`` /
``{"id","error"}``, pushes with an ``event`` key and no ``id``) without any
Minecraft connection.  Launched exactly the way the adapter launches the
real daemon::

    python fake_leaf_daemon.py --socket <path>

Behavior is driven by env vars (inherited through the adapter's spawn):

  FAKE_DAEMON_SPAWN_LOG  file to append one line ("spawn <pid>") per start —
                         lets tests count (re)spawns and kill leftovers.
  FAKE_DAEMON_MODE
      crash              append to spawn log, then exit(1) immediately
                         WITHOUT binding — simulates the Minecraft server
                         being down (the daemon exits non-zero when its bot
                         cannot connect).
      serve  (default)   bind the socket, accept clients; every fresh
                         connection gets {"event":"ready", ...}; requests
                         are answered per the protocol.  A ``say`` whose
                         message is "__exit__" makes the whole daemon
                         exit(1) (simulates a kick / disconnect).
  FAKE_DAEMON_SAY_LOG    file where received ``say`` request lines are
                         appended verbatim (JSON per line).
  FAKE_DAEMON_CHAT       optional JSON array of chat-event dicts pushed to a
                         connection right after it subscribes to "chat".
  MC_USERNAME            bot username reported in the ready event
                         (default mc_agent) — the adapter passes it through
                         when spawning.

Like the real daemon it refuses to bind over a live socket (exits 1, so a
spawn race has exactly one winner), removes a stale socket file, and keeps
serving when a client disconnects — the bot outlives clients.
"""
import fcntl
import json
import os
import socket
import sys
import threading


def send_line(conn, lock, obj):
    data = (json.dumps(obj) + "\n").encode("utf-8")
    try:
        with lock:
            conn.sendall(data)
    except OSError:
        pass


def handle_request(conn, lock, msg):
    method = msg.get("method")
    params = msg.get("params") or {}
    rid = msg.get("id")
    if method == "subscribe":
        events = params.get("events") or []
        send_line(conn, lock, {"id": rid, "result": {"subscribed": events}})
        if "chat" in events:
            for event in json.loads(os.environ.get("FAKE_DAEMON_CHAT", "[]")):
                send_line(conn, lock, event)
        return
    if method == "say":
        say_log = os.environ.get("FAKE_DAEMON_SAY_LOG")
        if say_log:
            with open(say_log, "a", encoding="utf-8") as f:
                f.write(json.dumps(msg) + "\n")
        if params.get("message") == "__exit__":
            os._exit(1)
        send_line(conn, lock, {"id": rid, "result": {"queued": 1}})
        return
    send_line(conn, lock, {"id": rid, "error": f"unknown_method: {method}"})


def serve_connection(conn, username):
    lock = threading.Lock()
    send_line(conn, lock, {"event": "ready", "username": username})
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
                handle_request(conn, lock, msg)
    except OSError:
        pass
    finally:
        try:
            conn.close()
        except OSError:
            pass


def main() -> int:
    args = sys.argv[1:]
    sock_path = None
    for i, a in enumerate(args):
        if a == "--socket" and i + 1 < len(args):
            sock_path = args[i + 1]
    sock_path = sock_path or os.environ.get("MC_LEAF_SOCKET")
    if not sock_path:
        print("fake daemon: no socket path", file=sys.stderr)
        return 2

    spawn_log = os.environ.get("FAKE_DAEMON_SPAWN_LOG")
    if spawn_log:
        with open(spawn_log, "a", encoding="utf-8") as f:
            f.write(f"spawn {os.getpid()}\n")

    if os.environ.get("FAKE_DAEMON_MODE") == "crash":
        return 1  # Minecraft server down: the daemon dies without binding

    # Single-owner guard (flock releases on process death, so a crashed
    # daemon never wedges the next one): the loser of a spawn race exits 1
    # without touching the winner's socket.
    lockf = open(sock_path + ".lock", "w")
    try:
        fcntl.flock(lockf, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return 1  # a live daemon owns this socket: refuse to bind over it
    try:
        os.unlink(sock_path)  # sole owner: a leftover file is stale
    except FileNotFoundError:
        pass

    username = os.environ.get("MC_USERNAME", "mc_agent")
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(sock_path)
    server.listen(16)
    while True:
        conn, _ = server.accept()
        threading.Thread(
            target=serve_connection, args=(conn, username), daemon=True
        ).start()


if __name__ == "__main__":
    sys.exit(main())
