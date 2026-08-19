#!/usr/bin/env python3
"""Fake mc-leaf chat relay for adapter tests.

Speaks the pinned relay protocol on stdio without any Minecraft connection.
Behavior is driven by env vars:

  FAKE_RELAY_SPAWN_LOG   file to append one line ("spawn <pid>") per start —
                         lets tests count restarts.
  FAKE_RELAY_MODE
      crash  (default)   append to spawn log, then exit(1) immediately —
                         simulates the Minecraft server being down.
      serve              emit the ready line, then loop: every stdin line is
                         appended verbatim to FAKE_RELAY_STDIN_LOG.  Lines of
                         the form {"type":"say","message":"__exit__"} make it
                         exit(1) (simulates a kick / disconnect).
  FAKE_RELAY_STDIN_LOG   file where "serve" mode records received stdin lines.
  FAKE_RELAY_CHAT        optional JSON array of chat events (dicts) that
                         "serve" mode emits right after ready.
"""
import json
import os
import sys


def main() -> int:
    spawn_log = os.environ.get("FAKE_RELAY_SPAWN_LOG")
    if spawn_log:
        with open(spawn_log, "a", encoding="utf-8") as f:
            f.write(f"spawn {os.getpid()}\n")

    mode = os.environ.get("FAKE_RELAY_MODE", "crash")
    if mode == "crash":
        print(json.dumps({"type": "error", "message": "connect ECONNREFUSED"}), flush=True)
        return 1

    username = os.environ.get("MC_USERNAME", "hermes")
    print(json.dumps({"type": "ready", "username": username}), flush=True)

    chat = os.environ.get("FAKE_RELAY_CHAT")
    if chat:
        for event in json.loads(chat):
            print(json.dumps(event), flush=True)

    stdin_log = os.environ.get("FAKE_RELAY_STDIN_LOG")
    for line in sys.stdin:
        line = line.rstrip("\n")
        if not line:
            continue
        if stdin_log:
            with open(stdin_log, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if obj.get("type") == "say" and obj.get("message") == "__exit__":
            return 1
    return 1  # stdin closed == parent went away; exit non-zero like the real relay


if __name__ == "__main__":
    sys.exit(main())
