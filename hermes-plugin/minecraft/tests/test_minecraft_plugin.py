"""Tests for the Hermes minecraft platform plugin.

Stdlib-only (unittest + asyncio) so they run with the Hermes venv python,
which has no pytest:

    ~/.hermes/hermes-agent/venv/bin/python -m unittest discover \
        -s hermes-plugin/minecraft/tests -v

The relay is faked by tests/fake_relay.py (the pinned stdio JSON protocol,
no Minecraft connection).  No test talks to a real Minecraft server or a
running gateway.
"""
import asyncio
import importlib.util
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERMES_REPO = Path("~/.hermes/hermes-agent").expanduser()
PLUGIN_DIR = Path(__file__).resolve().parent.parent
FAKE_RELAY = str(Path(__file__).resolve().parent / "fake_relay.py")

sys.path.insert(0, str(HERMES_REPO))

# Import the adapter module directly (absolute imports only, no package needed)
_spec = importlib.util.spec_from_file_location(
    "minecraft_plugin_adapter", PLUGIN_DIR / "adapter.py"
)
adapter_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(adapter_mod)

from gateway.config import PlatformConfig  # noqa: E402


def _register_platform_once():
    """Register the plugin with the real registry, as the gateway would.

    In production the plugin manager calls register(ctx) before any adapter
    is constructed; Platform("minecraft") only resolves once the registry
    knows the name.  Mirror that ordering here (re-registration is
    last-writer-wins, so individual tests may register again).
    """
    from hermes_cli.plugins import PluginContext, PluginManager, PluginManifest
    manifest = PluginManifest(
        name="minecraft-platform", kind="platform",
        source="user", path=str(PLUGIN_DIR), key="minecraft-platform",
    )
    adapter_mod.register(PluginContext(manifest, PluginManager()))


_register_platform_once()


# Env vars the adapter reads — cleared for deterministic tests.
_MC_ENV_VARS = [
    "MINECRAFT_RELAY_SCRIPT", "MINECRAFT_HOST", "MINECRAFT_PORT",
    "MINECRAFT_USERNAME", "MINECRAFT_TRIGGER_PREFIXES", "MINECRAFT_NODE_BIN",
    "MINECRAFT_ALLOWED_USERS", "MINECRAFT_ALLOW_ALL_USERS",
    "MINECRAFT_HOME_CHANNEL", "MINECRAFT_CHAT_ID",
    "MINECRAFT_BACKOFF_BASE", "MINECRAFT_BACKOFF_MAX",
    "MINECRAFT_PLATFORM_HINT",
]


def _clean_env():
    return mock.patch.dict(os.environ, {}, clear=False), None


class CleanEnvTestCase(unittest.TestCase):
    def setUp(self):
        self._patcher = mock.patch.dict(os.environ)
        self._patcher.start()
        for var in _MC_ENV_VARS:
            os.environ.pop(var, None)

    def tearDown(self):
        self._patcher.stop()


def make_adapter(**extra):
    extra.setdefault("relay_script", FAKE_RELAY)
    extra.setdefault("node_bin", sys.executable)
    cfg = PlatformConfig(enabled=True, extra=extra)
    return adapter_mod.MinecraftAdapter(cfg)


# ---------------------------------------------------------------------------
# Trigger prefix logic (pure functions)
# ---------------------------------------------------------------------------

class TestTriggerPrefix(CleanEnvTestCase):
    def test_defaults(self):
        self.assertEqual(
            adapter_mod.parse_trigger_prefixes(None),
            list(adapter_mod.DEFAULT_TRIGGER_PREFIXES),
        )
        # Blank / invalid values fall back to defaults (never silently open)
        self.assertEqual(
            adapter_mod.parse_trigger_prefixes(""),
            list(adapter_mod.DEFAULT_TRIGGER_PREFIXES),
        )
        self.assertEqual(
            adapter_mod.parse_trigger_prefixes(42),
            list(adapter_mod.DEFAULT_TRIGGER_PREFIXES),
        )

    def test_star_disables_requirement(self):
        self.assertIsNone(adapter_mod.parse_trigger_prefixes("*"))
        self.assertIsNone(adapter_mod.parse_trigger_prefixes(["hermes", "*"]))

    def test_custom_values(self):
        self.assertEqual(adapter_mod.parse_trigger_prefixes("bot , @"), ["bot", "@"])
        self.assertEqual(adapter_mod.parse_trigger_prefixes(["!"]), ["!"])

    def test_match_word_prefix(self):
        prefixes = ["hermes", "!"]
        m = adapter_mod.match_trigger
        self.assertEqual(m("hermes get me wood", prefixes), "get me wood")
        self.assertEqual(m("Hermes, come here", prefixes), "come here")
        self.assertEqual(m("HERMES: help", prefixes), "help")
        self.assertEqual(m("!mine stone", prefixes), "mine stone")
        self.assertEqual(m("  hermes   dig down  ", prefixes), "dig down")

    def test_no_match(self):
        prefixes = ["hermes", "!"]
        m = adapter_mod.match_trigger
        self.assertIsNone(m("what a nice day", prefixes))
        self.assertIsNone(m("hermesburg is a city", prefixes))  # word boundary
        self.assertIsNone(m("hermes", prefixes))  # bare prefix, nothing to answer
        self.assertIsNone(m("", prefixes))
        self.assertIsNone(m("   ", prefixes))
        self.assertIsNone(m(None, prefixes))

    def test_prefix_disabled(self):
        m = adapter_mod.match_trigger
        self.assertEqual(m("any old chatter", None), "any old chatter")
        self.assertIsNone(m("   ", None))


# ---------------------------------------------------------------------------
# Inbound line-protocol handling
# ---------------------------------------------------------------------------

class TestInboundDispatch(CleanEnvTestCase, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.adapter = make_adapter()
        self.events = []

        async def record(event):
            self.events.append(event)

        # Bypass the gateway's busy/debounce machinery — we test dispatch.
        self.adapter.handle_message = record

    async def test_chat_with_prefix_dispatches(self):
        await self.adapter._handle_relay_line(json.dumps({
            "type": "chat", "username": "glitchxx0",
            "message": "hermes get me wood", "timestamp": 1787164341.3,
        }))
        self.assertEqual(len(self.events), 1)
        event = self.events[0]
        self.assertEqual(event.text, "get me wood")
        self.assertEqual(event.source.user_id, "glitchxx0")
        self.assertEqual(event.source.user_name, "glitchxx0")
        self.assertEqual(event.source.chat_id, "minecraft")
        self.assertEqual(event.source.chat_type, "group")

    async def test_chat_without_prefix_ignored(self):
        await self.adapter._handle_relay_line(json.dumps({
            "type": "chat", "username": "glitchxx0",
            "message": "anyone seen my horse", "timestamp": 1.0,
        }))
        self.assertEqual(self.events, [])

    async def test_own_message_ignored(self):
        await self.adapter._handle_relay_line(json.dumps(
            {"type": "ready", "username": "hermes2"}))
        self.assertTrue(self.adapter._relay_ready)
        self.assertEqual(self.adapter._relay_username, "hermes2")
        await self.adapter._handle_relay_line(json.dumps({
            "type": "chat", "username": "Hermes2",
            "message": "hermes hello", "timestamp": 1.0,
        }))
        self.assertEqual(self.events, [])

    async def test_allowlist_filters(self):
        adapter = make_adapter(allowed_users=["Steve"])
        adapter.handle_message = self.adapter.handle_message
        await adapter._handle_relay_line(json.dumps({
            "type": "chat", "username": "griefer", "message": "!do bad things",
        }))
        self.assertEqual(self.events, [])
        await adapter._handle_relay_line(json.dumps({
            "type": "chat", "username": "steve", "message": "!craft a pick",
        }))
        self.assertEqual(len(self.events), 1)
        self.assertEqual(self.events[0].text, "craft a pick")

    async def test_malformed_lines_survive(self):
        for line in [
            "not json at all",
            "{truncated",
            "[1,2,3]",
            json.dumps({"type": "chat"}),                     # missing fields
            json.dumps({"type": "chat", "username": 7, "message": "x"}),
            json.dumps({"type": "chat", "username": "a", "message": ""}),
            json.dumps({"type": "wat"}),
            json.dumps({"type": "error", "message": "boom"}),
            json.dumps({"type": "chat", "username": "a",
                        "message": "hermes hi", "timestamp": "junk"}),
        ]:
            await self.adapter._handle_relay_line(line)
        # Only the last line (bad timestamp but valid otherwise) dispatches.
        self.assertEqual(len(self.events), 1)
        self.assertEqual(self.events[0].text, "hi")

    async def test_prefix_star_dispatches_everything(self):
        adapter = make_adapter(trigger_prefixes="*")
        adapter.handle_message = self.adapter.handle_message
        await adapter._handle_relay_line(json.dumps({
            "type": "chat", "username": "steve", "message": "just talking",
        }))
        self.assertEqual(len(self.events), 1)
        self.assertEqual(self.events[0].text, "just talking")


# ---------------------------------------------------------------------------
# Relay supervision: spawn, ready, send, restart with backoff
# ---------------------------------------------------------------------------

class TestSupervision(CleanEnvTestCase, unittest.IsolatedAsyncioTestCase):
    async def _wait_for(self, predicate, timeout=5.0, what="condition"):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            await asyncio.sleep(0.02)
        self.fail(f"timed out waiting for {what}")

    async def test_send_roundtrip_through_fake_relay(self):
        with tempfile.TemporaryDirectory() as td:
            stdin_log = Path(td) / "stdin.log"
            os.environ["FAKE_RELAY_MODE"] = "serve"
            os.environ["FAKE_RELAY_STDIN_LOG"] = str(stdin_log)
            adapter = make_adapter()
            try:
                self.assertTrue(await adapter.connect())
                await self._wait_for(lambda: adapter._relay_ready, what="relay ready")
                result = await adapter.send("minecraft", "on it — heading to the forest")
                self.assertTrue(result.success, result.error)
                await self._wait_for(stdin_log.exists, what="stdin log")
                await self._wait_for(
                    lambda: stdin_log.read_text().strip() != "", what="say line")
                line = stdin_log.read_text().strip().splitlines()[0]
                obj = json.loads(line)
                self.assertEqual(obj, {
                    "type": "say", "message": "on it — heading to the forest"})
            finally:
                await adapter.disconnect()
            self.assertIsNone(adapter._proc)

    async def test_send_fails_retryable_before_ready(self):
        adapter = make_adapter()
        result = await adapter.send("minecraft", "hello")
        self.assertFalse(result.success)
        self.assertTrue(result.retryable)

    async def test_crash_restarts_are_backoff_throttled(self):
        with tempfile.TemporaryDirectory() as td:
            spawn_log = Path(td) / "spawns.log"
            os.environ["FAKE_RELAY_MODE"] = "crash"
            os.environ["FAKE_RELAY_SPAWN_LOG"] = str(spawn_log)
            adapter = make_adapter(backoff_base=0.1, backoff_max=0.4)
            try:
                self.assertTrue(await adapter.connect())
                await asyncio.sleep(1.5)
            finally:
                await adapter.disconnect()
            spawns = spawn_log.read_text().strip().splitlines()
            # It must restart (supervision works) ...
            self.assertGreaterEqual(len(spawns), 2, "relay was never restarted")
            # ... but exponential backoff must throttle the crash loop.
            # With base=0.1 max=0.4: spawns at ~0, .1, .3, .7, 1.1, 1.5 → ≤7.
            # A spawn storm (no backoff) would produce dozens in 1.5s.
            self.assertLessEqual(len(spawns), 8, f"spawn storm: {len(spawns)} spawns in 1.5s")
            count_after = len(spawns)
            await asyncio.sleep(0.4)
            spawns_later = spawn_log.read_text().strip().splitlines()
            self.assertEqual(len(spawns_later), count_after,
                             "relay respawned after disconnect()")

    async def test_relay_death_then_recovery(self):
        """Relay exits non-zero mid-session; supervisor brings it back."""
        with tempfile.TemporaryDirectory() as td:
            spawn_log = Path(td) / "spawns.log"
            os.environ["FAKE_RELAY_MODE"] = "serve"
            os.environ["FAKE_RELAY_SPAWN_LOG"] = str(spawn_log)
            adapter = make_adapter(backoff_base=0.05, backoff_max=0.2)
            try:
                self.assertTrue(await adapter.connect())
                await self._wait_for(lambda: adapter._relay_ready, what="relay ready")
                first_pid = adapter._proc.pid
                # Ask the fake relay to die (simulated kick/disconnect).
                await adapter.send("minecraft", "__exit__")
                await self._wait_for(
                    lambda: adapter._relay_ready and adapter._proc
                    and adapter._proc.pid != first_pid,
                    what="relay restart")
                result = await adapter.send("minecraft", "back online")
                self.assertTrue(result.success, result.error)
            finally:
                await adapter.disconnect()

    async def test_connect_fails_on_missing_script(self):
        adapter = make_adapter(relay_script="/nonexistent/chat_relay.mjs")
        self.assertFalse(await adapter.connect())
        self.assertFalse(adapter.is_connected)


# ---------------------------------------------------------------------------
# Plugin registration against the real Hermes plugin context
# ---------------------------------------------------------------------------

class TestRegistration(CleanEnvTestCase):
    def test_register_with_real_plugin_context(self):
        from hermes_cli.plugins import PluginContext, PluginManager, PluginManifest
        from gateway.platform_registry import platform_registry
        from gateway.config import Platform

        manifest = PluginManifest(
            name="minecraft-platform", kind="platform",
            source="user", path=str(PLUGIN_DIR), key="minecraft",
        )
        ctx = PluginContext(manifest, PluginManager())
        adapter_mod.register(ctx)

        entry = platform_registry.get("minecraft")
        self.assertIsNotNone(entry)
        self.assertEqual(entry.label, "Minecraft")
        self.assertEqual(entry.allowed_users_env, "MINECRAFT_ALLOWED_USERS")
        self.assertEqual(entry.allow_all_env, "MINECRAFT_ALLOW_ALL_USERS")
        self.assertIn("256 characters", entry.platform_hint)
        self.assertFalse(entry.allow_update_command)
        # Dynamic Platform enum member resolves once registered
        self.assertEqual(Platform("minecraft").value, "minecraft")
        self.assertIs(Platform("minecraft"), Platform("minecraft"))
        # The factory builds a working adapter from a PlatformConfig
        adapter = entry.adapter_factory(PlatformConfig(
            enabled=True,
            extra={"relay_script": FAKE_RELAY, "node_bin": sys.executable},
        ))
        self.assertEqual(adapter.name, "Minecraft")
        self.assertTrue(adapter.splits_long_messages)

    def test_plugin_yaml_parses(self):
        import yaml
        data = yaml.safe_load((PLUGIN_DIR / "plugin.yaml").read_text())
        self.assertEqual(data["kind"], "platform")
        self.assertEqual(data["name"], "minecraft-platform")
        self.assertEqual(
            [e["name"] for e in data["requires_env"]], ["MINECRAFT_RELAY_SCRIPT"])
        self.assertTrue(all("name" in e and "description" in e
                            for e in data["optional_env"]))

    def test_manifest_discoverable_by_plugin_manager(self):
        """The real scanner parses this directory as a platform plugin."""
        from hermes_cli.plugins import PluginManager
        pm = PluginManager()
        manifests = pm._scan_directory(PLUGIN_DIR.parent, source="user")
        ours = [m for m in manifests if m.name == "minecraft-platform"]
        self.assertEqual(len(ours), 1)
        self.assertEqual(ours[0].kind, "platform")
        # For a flat plugin the enable key is the manifest name — this is
        # what must appear in config.yaml plugins.enabled.
        self.assertEqual(ours[0].key or ours[0].name, "minecraft-platform")


if __name__ == "__main__":
    unittest.main()
