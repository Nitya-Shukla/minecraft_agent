"""Tests for platform.py: MinecraftAdapter's connect/send/dispatch lifecycle.

Uses the REAL Hermes framework (gateway.platforms.base.BasePlatformAdapter,
MessageEvent, SendResult, PlatformConfig) -- never a hand-rolled stand-in
for it -- and fakes only the mc-bot chat socket itself
(tests/fake_chat_server.py), per design spec §6 ("fake the data, not the
library") and the task-16 brief.

Run with the Hermes venv (no pytest there):
    ~/.hermes/hermes-agent/venv/bin/python -m unittest discover \\
        -s hermes-plugin/minecraft/tests -v
"""
import asyncio
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fake_chat_server import FakeChatServer
from pkgload import load_submodule, PLUGIN_DIR

from gateway.config import PlatformConfig  # noqa: E402

platform = load_submodule("platform")
registration = load_submodule("registration")


def _register_platform_once():
    """Register the plugin with the real registry, as the gateway would,
    before constructing any adapter -- Platform("minecraft") only resolves
    once the dynamic-enum registry knows the name (gateway/config.py's
    Platform._missing_)."""
    from hermes_cli.plugins import PluginContext, PluginManager, PluginManifest
    manifest = PluginManifest(
        name="minecraft-platform", kind="platform",
        source="user", path=str(PLUGIN_DIR), key="minecraft-platform",
    )
    registration.register(PluginContext(manifest, PluginManager()))


_register_platform_once()

_MC_ENV_VARS = [
    "MINECRAFT_SOCKET_PATH", "MC_CHAT_SOCKET", "MINECRAFT_TRIGGER_PREFIXES",
    "MINECRAFT_ALLOWED_USERS", "MINECRAFT_ALLOW_ALL_USERS",
    "MINECRAFT_HOME_CHANNEL", "MINECRAFT_CHAT_ID", "MINECRAFT_PLATFORM_HINT",
    "MINECRAFT_BACKOFF_BASE", "MINECRAFT_BACKOFF_MAX",
]


class CleanEnvTestCase(unittest.TestCase):
    def setUp(self):
        self._patcher = mock.patch.dict(os.environ)
        self._patcher.start()
        for var in _MC_ENV_VARS:
            os.environ.pop(var, None)

    def tearDown(self):
        self._patcher.stop()


def make_adapter(**extra):
    extra.setdefault("socket_path", "/nonexistent/mc-bot-chat-test.sock")
    cfg = PlatformConfig(enabled=True, extra=extra)
    return platform.MinecraftAdapter(cfg)


# ---------------------------------------------------------------------------
# Inbound dispatch through the real adapter (no live socket -- calling the
# handler method directly, same pattern the old suite used).
# ---------------------------------------------------------------------------

class TestInboundDispatch(CleanEnvTestCase, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.adapter = make_adapter()
        self.events = []

        async def record(event):
            self.events.append(event)

        self.adapter.handle_message = record

    async def test_chat_with_prefix_dispatches(self):
        await self.adapter._on_protocol_event({
            "event": "chat", "username": "glitchxx0",
            "message": "hermes get me wood", "timestamp": 1787164341.3,
        })
        self.assertEqual(len(self.events), 1)
        event = self.events[0]
        self.assertEqual(event.text, "get me wood")
        self.assertEqual(event.source.user_id, "glitchxx0")
        self.assertEqual(event.source.chat_id, "minecraft")
        self.assertEqual(event.source.chat_type, "group")

    async def test_chat_without_prefix_ignored(self):
        await self.adapter._on_protocol_event({
            "event": "chat", "username": "glitchxx0",
            "message": "anyone seen my horse", "timestamp": 1.0,
        })
        self.assertEqual(self.events, [])

    async def test_bang_prefix_dispatches(self):
        await self.adapter._on_protocol_event({
            "event": "chat", "username": "steve", "message": "!craft a pick", "timestamp": 1.0,
        })
        self.assertEqual(len(self.events), 1)
        self.assertEqual(self.events[0].text, "craft a pick")

    async def test_ready_event_is_not_dispatched_as_chat(self):
        await self.adapter._on_protocol_event({"event": "ready", "username": "mc_agent"})
        self.assertEqual(self.events, [])

    async def test_message_ids_are_unique_within_one_millisecond(self):
        for i in range(5):
            await self.adapter._on_protocol_event({
                "event": "chat", "username": "glitchxx0",
                "message": f"hermes msg {i}", "timestamp": 1787164341.3,
            })
        ids = [e.message_id for e in self.events]
        self.assertEqual(len(set(ids)), 5, f"colliding message_ids: {ids}")

    async def test_malformed_events_survive(self):
        for obj in [
            {"event": "chat"},  # missing fields
            {"event": "chat", "username": 7, "message": "x"},
            {"event": "chat", "username": "a", "message": ""},
            {"event": "wat"},
            {"no_event_key": True},
            {"event": "chat", "username": "a", "message": "hermes hi", "timestamp": "junk"},
        ]:
            await self.adapter._on_protocol_event(obj)
        # Only the last (bad timestamp, otherwise valid) dispatches.
        self.assertEqual(len(self.events), 1)
        self.assertEqual(self.events[0].text, "hi")

    async def test_prefix_star_dispatches_everything(self):
        adapter = make_adapter(trigger_prefixes="*")
        adapter.handle_message = self.adapter.handle_message
        await adapter._on_protocol_event({
            "event": "chat", "username": "steve", "message": "just talking", "timestamp": 1.0,
        })
        self.assertEqual(len(self.events), 1)
        self.assertEqual(self.events[0].text, "just talking")

    async def test_own_echo_defensive_check_is_username_exact_not_prefix(self):
        """Optional per the brief (suppression already happens server-side),
        but if present it must not falsely suppress a genuinely different
        player whose name happens to start the same way."""
        await self.adapter._on_protocol_event({"event": "ready", "username": "mc_agent"})
        await self.adapter._on_protocol_event({
            "event": "chat", "username": "mc_agent2", "message": "hermes hello", "timestamp": 1.0,
        })
        self.assertEqual(len(self.events), 1, "a different, similarly-named player was wrongly suppressed")
        self.assertEqual(self.events[0].source.user_id, "mc_agent2")


# ---------------------------------------------------------------------------
# send() -- writes a well-formed `say` line, no ack-waiting.
# ---------------------------------------------------------------------------

class SendTestCase(CleanEnvTestCase, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.tmp = Path(tempfile.mkdtemp(prefix="mcplat-"))
        self.sock_path = str(self.tmp / "chat.sock")
        self.server = FakeChatServer(self.sock_path)
        self.server.start()

    def tearDown(self):
        self.server.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)
        super().tearDown()


class TestSend(SendTestCase):
    async def test_send_before_connect_is_retryable_failure(self):
        adapter = make_adapter(socket_path=self.sock_path)
        result = await adapter.send("minecraft", "hello")
        self.assertFalse(result.success)
        self.assertTrue(result.retryable)

    async def test_send_writes_well_formed_say_line_without_waiting_for_ack(self):
        adapter = make_adapter(socket_path=self.sock_path, backoff_base=0.01, backoff_max=0.05)
        try:
            self.assertTrue(await adapter.connect())
            deadline = asyncio.get_event_loop().time() + 5.0
            while not adapter._supervisor.is_connected and asyncio.get_event_loop().time() < deadline:
                await asyncio.sleep(0.02)
            # The fake server never acknowledges `say` in any way -- if
            # send() waited for anything, this would hang until the outer
            # wait_for below fires as a real failure.
            result = await asyncio.wait_for(
                adapter.send("minecraft", "on it — heading to the forest"), timeout=1.0,
            )
            self.assertTrue(result.success, result.error)
            while not self.server.say_lines and asyncio.get_event_loop().time() < deadline:
                await asyncio.sleep(0.02)
            self.assertEqual(
                self.server.say_lines,
                [{"type": "say", "message": "on it — heading to the forest"}],
            )
        finally:
            await adapter.disconnect()

    async def test_chat_pushes_dispatch_through_the_gate_over_a_real_socket(self):
        adapter = make_adapter(socket_path=self.sock_path, backoff_base=0.01, backoff_max=0.05)
        events = []

        async def record(event):
            events.append(event)

        adapter.handle_message = record
        try:
            self.assertTrue(await adapter.connect())
            deadline = asyncio.get_event_loop().time() + 5.0
            while not adapter._supervisor.is_connected and asyncio.get_event_loop().time() < deadline:
                await asyncio.sleep(0.02)
            self.server.broadcast({
                "event": "chat", "username": "steve", "message": "hermes get wood", "timestamp": 1.0,
            })
            self.server.broadcast({
                "event": "chat", "username": "steve", "message": "unprefixed chatter", "timestamp": 2.0,
            })
            while not events and asyncio.get_event_loop().time() < deadline:
                await asyncio.sleep(0.02)
            await asyncio.sleep(0.2)  # give the unprefixed line a chance to (wrongly) dispatch
        finally:
            await adapter.disconnect()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].text, "get wood")
        self.assertEqual(events[0].source.user_id, "steve")


# ---------------------------------------------------------------------------
# Reconnect / backoff through the adapter's own supervisor wiring.
# ---------------------------------------------------------------------------

class TestReconnect(SendTestCase):
    async def test_reconnects_after_server_drops_connection(self):
        adapter = make_adapter(socket_path=self.sock_path, backoff_base=0.02, backoff_max=0.1)
        try:
            self.assertTrue(await adapter.connect())
            deadline = asyncio.get_event_loop().time() + 5.0
            while not adapter._supervisor.is_connected and asyncio.get_event_loop().time() < deadline:
                await asyncio.sleep(0.02)
            self.server.stop()
            while adapter._supervisor.is_connected and asyncio.get_event_loop().time() < deadline:
                await asyncio.sleep(0.02)
            self.assertFalse(adapter._supervisor.is_connected)

            # Bring a fresh server up on the same path and confirm the
            # supervisor's retry loop reconnects to it on its own.
            self.server = FakeChatServer(self.sock_path)
            self.server.start()
            while not adapter._supervisor.is_connected and asyncio.get_event_loop().time() < deadline:
                await asyncio.sleep(0.02)
            self.assertTrue(adapter._supervisor.is_connected)
        finally:
            await adapter.disconnect()


if __name__ == "__main__":
    unittest.main()
