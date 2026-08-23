"""Tests for protocol.py: the raw wire-protocol client.

Speaks Task 14's pinned protocol directly against a real Unix domain socket
(``tests/fake_chat_server.py``), never against a hand-rolled in-memory stand-in
for the socket itself -- only the mc-bot PROCESS on the other end is faked.

Run with the Hermes venv (stdlib unittest + asyncio, no pytest):

    ~/.hermes/hermes-agent/venv/bin/python -m unittest discover \\
        -s hermes-plugin/minecraft/tests -v

Socket files live in short tempfile.mkdtemp() dirs: AF_UNIX paths are limited
to ~108 bytes.
"""
import asyncio
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from fake_chat_server import FakeChatServer
from pkgload import load_submodule

protocol = load_submodule("protocol")


class ProtocolTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mcp-"))
        self.sock_path = str(self.tmp / "chat.sock")
        self.server = FakeChatServer(self.sock_path)
        self.server.start()

    def tearDown(self):
        self.server.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)


class TestParsing(unittest.TestCase):
    def test_parses_well_formed_object_line(self):
        obj = protocol.parse_server_line(json.dumps({"event": "chat", "username": "a", "message": "hi"}))
        self.assertEqual(obj, {"event": "chat", "username": "a", "message": "hi"})

    def test_rejects_malformed_json(self):
        self.assertIsNone(protocol.parse_server_line("not json at all"))
        self.assertIsNone(protocol.parse_server_line("{truncated"))

    def test_rejects_non_object_json(self):
        self.assertIsNone(protocol.parse_server_line("[1,2,3]"))
        self.assertIsNone(protocol.parse_server_line('"just a string"'))
        self.assertIsNone(protocol.parse_server_line("42"))

    def test_blank_line_is_none(self):
        self.assertIsNone(protocol.parse_server_line(""))
        self.assertIsNone(protocol.parse_server_line("   "))

    def test_build_say_command_shape(self):
        line = protocol.build_say_line("on it")
        obj = json.loads(line.decode("utf-8").rstrip("\n"))
        self.assertEqual(obj, {"type": "say", "message": "on it"})
        self.assertTrue(line.endswith(b"\n"))


class TestConnectionEvents(ProtocolTestCase):
    async def test_ready_event_arrives_first(self):
        conn = await protocol.ProtocolConnection.open(self.sock_path)
        try:
            events = conn.events()
            first = await events.__anext__()
            self.assertEqual(first, {"event": "ready", "username": "mc_agent"})
        finally:
            await conn.close()

    async def test_chat_events_are_yielded_in_order(self):
        conn = await protocol.ProtocolConnection.open(self.sock_path)
        try:
            events = conn.events()
            await events.__anext__()  # ready
            self.server.broadcast({"event": "chat", "username": "steve", "message": "hermes hi", "timestamp": 1.0})
            self.server.broadcast({"event": "chat", "username": "steve", "message": "second", "timestamp": 2.0})
            first = await asyncio.wait_for(events.__anext__(), timeout=5.0)
            second = await asyncio.wait_for(events.__anext__(), timeout=5.0)
            self.assertEqual(first["message"], "hermes hi")
            self.assertEqual(second["message"], "second")
        finally:
            await conn.close()

    async def test_malformed_line_is_skipped_not_fatal(self):
        """A garbled push must not stop the read loop -- the next
        well-formed line must still arrive."""
        conn = await protocol.ProtocolConnection.open(self.sock_path)
        try:
            events = conn.events()
            await events.__anext__()  # ready
            self.server.broadcast_raw("not json at all, whoops")
            self.server.broadcast({"event": "chat", "username": "steve", "message": "still here", "timestamp": 1.0})
            nxt = await asyncio.wait_for(events.__anext__(), timeout=5.0)
            self.assertEqual(nxt["message"], "still here")
        finally:
            await conn.close()

    async def test_generator_ends_on_server_close(self):
        conn = await protocol.ProtocolConnection.open(self.sock_path)
        try:
            events = conn.events()
            await events.__anext__()  # ready
            self.server.stop()
            with self.assertRaises(StopAsyncIteration):
                await asyncio.wait_for(events.__anext__(), timeout=5.0)
        finally:
            await conn.close()

    async def test_send_say_writes_well_formed_line(self):
        conn = await protocol.ProtocolConnection.open(self.sock_path)
        try:
            ok = conn.send_say("on it — heading to the forest")
            self.assertTrue(ok)
            deadline = asyncio.get_event_loop().time() + 5.0
            while not self.server.say_lines and asyncio.get_event_loop().time() < deadline:
                await asyncio.sleep(0.02)
            self.assertEqual(len(self.server.say_lines), 1)
            self.assertEqual(
                self.server.say_lines[0],
                {"type": "say", "message": "on it — heading to the forest"},
            )
        finally:
            await conn.close()

    async def test_send_say_after_close_fails_without_raising(self):
        conn = await protocol.ProtocolConnection.open(self.sock_path)
        await conn.close()
        ok = conn.send_say("too late")
        self.assertFalse(ok)


if __name__ == "__main__":
    unittest.main()
