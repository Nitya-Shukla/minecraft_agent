"""Tests for the Hermes minecraft platform plugin.

Stdlib-only (unittest + asyncio) so they run with the Hermes venv python,
which has no pytest:

    ~/.hermes/hermes-agent/venv/bin/python -m unittest discover \
        -s hermes-plugin/minecraft/tests -v

The mc-leaf daemon is faked by tests/fake_leaf_daemon.py (the pinned
Unix-socket JSON protocol, no Minecraft connection).  No test talks to a
real Minecraft server, a real daemon, or a running gateway.

Socket files live in short tempfile.mkdtemp() dirs: AF_UNIX paths are
limited to ~108 bytes.
"""
import asyncio
import importlib.util
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERMES_REPO = Path("~/.hermes/hermes-agent").expanduser()
PLUGIN_DIR = Path(__file__).resolve().parent.parent
FAKE_DAEMON = str(Path(__file__).resolve().parent / "fake_leaf_daemon.py")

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


# Env vars the adapter (and the fake daemon) read — cleared for determinism.
_MC_ENV_VARS = [
    "MINECRAFT_SOCKET_PATH", "MC_LEAF_SOCKET", "MINECRAFT_DAEMON_SCRIPT",
    "MINECRAFT_HOST", "MINECRAFT_PORT",
    "MINECRAFT_USERNAME", "MINECRAFT_TRIGGER_PREFIXES", "MINECRAFT_NODE_BIN",
    "MINECRAFT_ALLOWED_USERS", "MINECRAFT_ALLOW_ALL_USERS",
    "MINECRAFT_HOME_CHANNEL", "MINECRAFT_CHAT_ID",
    "MINECRAFT_BACKOFF_BASE", "MINECRAFT_BACKOFF_MAX",
    "MINECRAFT_PLATFORM_HINT",
    "FAKE_DAEMON_SPAWN_LOG", "FAKE_DAEMON_MODE", "FAKE_DAEMON_SAY_LOG",
    "FAKE_DAEMON_CHAT", "MC_USERNAME",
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
    extra.setdefault("socket_path", "/nonexistent/mc-leaf-test.sock")
    extra.setdefault("daemon_script", FAKE_DAEMON)
    extra.setdefault("node_bin", sys.executable)
    extra.setdefault("connect_timeout", 3.0)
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
# Inbound line-protocol handling (daemon pushes and responses)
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
        await self.adapter._handle_daemon_line(json.dumps({
            "event": "chat", "username": "glitchxx0",
            "message": "hermes get me wood", "timestamp": 1787164341.3,
        }))
        self.assertEqual(len(self.events), 1)
        event = self.events[0]
        self.assertEqual(event.text, "get me wood")
        self.assertEqual(event.source.user_id, "glitchxx0")
        self.assertEqual(event.source.user_name, "glitchxx0")
        self.assertEqual(event.source.chat_id, "minecraft")
        self.assertEqual(event.source.chat_type, "group")

    async def test_message_ids_are_unique_within_one_millisecond(self):
        """message_id used to be str(int(time.time()*1000)): two chat lines
        arriving in the same millisecond got the SAME id, and downstream
        dedup/reply plumbing keyed on it silently collapsed them."""
        for i in range(5):
            await self.adapter._handle_daemon_line(json.dumps({
                "event": "chat", "username": "glitchxx0",
                "message": f"hermes msg {i}", "timestamp": 1787164341.3,
            }))
        self.assertEqual(len(self.events), 5)
        ids = [e.message_id for e in self.events]
        self.assertEqual(len(set(ids)), 5, f"colliding message_ids: {ids}")

    async def test_chat_without_prefix_ignored(self):
        await self.adapter._handle_daemon_line(json.dumps({
            "event": "chat", "username": "glitchxx0",
            "message": "anyone seen my horse", "timestamp": 1.0,
        }))
        self.assertEqual(self.events, [])

    async def test_ready_event_marks_daemon_ready(self):
        self.assertFalse(self.adapter._daemon_ready)
        await self.adapter._handle_daemon_line(json.dumps(
            {"event": "ready", "username": "mc_agent2"}))
        self.assertTrue(self.adapter._daemon_ready)
        self.assertEqual(self.adapter._daemon_username, "mc_agent2")

    async def test_own_message_ignored(self):
        """The bot's own chat must never come back as an inbound message —
        the agent would talk to itself."""
        await self.adapter._handle_daemon_line(json.dumps(
            {"event": "ready", "username": "mc_agent2"}))
        await self.adapter._handle_daemon_line(json.dumps({
            "event": "chat", "username": "Mc_Agent2",
            "message": "hermes hello", "timestamp": 1.0,
        }))
        self.assertEqual(self.events, [])

    async def test_allowlist_filters(self):
        adapter = make_adapter(allowed_users=["Steve"])
        adapter.handle_message = self.adapter.handle_message
        await adapter._handle_daemon_line(json.dumps({
            "event": "chat", "username": "griefer", "message": "!do bad things",
        }))
        self.assertEqual(self.events, [])
        await adapter._handle_daemon_line(json.dumps({
            "event": "chat", "username": "steve", "message": "!craft a pick",
        }))
        self.assertEqual(len(self.events), 1)
        self.assertEqual(self.events[0].text, "craft a pick")

    async def test_responses_are_not_dispatched_as_chat(self):
        """Lines with an id are RPC responses (say/subscribe results), never
        inbound messages."""
        await self.adapter._handle_daemon_line(json.dumps(
            {"id": 1, "result": {"queued": 1}}))
        await self.adapter._handle_daemon_line(json.dumps(
            {"id": 2, "error": "bot_not_spawned"}))
        self.assertEqual(self.events, [])

    async def test_malformed_lines_survive(self):
        for line in [
            "not json at all",
            "{truncated",
            "[1,2,3]",
            json.dumps({"event": "chat"}),                     # missing fields
            json.dumps({"event": "chat", "username": 7, "message": "x"}),
            json.dumps({"event": "chat", "username": "a", "message": ""}),
            json.dumps({"event": "wat"}),
            json.dumps({"no_event_no_id": True}),
            json.dumps({"event": "chat", "username": "a",
                        "message": "hermes hi", "timestamp": "junk"}),
        ]:
            await self.adapter._handle_daemon_line(line)
        # Only the last line (bad timestamp but valid otherwise) dispatches.
        self.assertEqual(len(self.events), 1)
        self.assertEqual(self.events[0].text, "hi")

    async def test_prefix_star_dispatches_everything(self):
        adapter = make_adapter(trigger_prefixes="*")
        adapter.handle_message = self.adapter.handle_message
        await adapter._handle_daemon_line(json.dumps({
            "event": "chat", "username": "steve", "message": "just talking",
        }))
        self.assertEqual(len(self.events), 1)
        self.assertEqual(self.events[0].text, "just talking")


# ---------------------------------------------------------------------------
# Daemon connection supervision: connect, spawn-if-absent, subscribe, say,
# reconnect with backoff. The daemon is shared — it must survive disconnect().
# ---------------------------------------------------------------------------

class SupervisionTestCase(CleanEnvTestCase, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.tmp = Path(tempfile.mkdtemp(prefix="mcplug-"))
        self.sock_path = self.tmp / "leaf.sock"
        self.spawn_log = self.tmp / "spawns.log"
        os.environ["FAKE_DAEMON_SPAWN_LOG"] = str(self.spawn_log)

    def tearDown(self):
        for pid in self._spawned_pids():
            try:
                os.kill(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        shutil.rmtree(self.tmp, ignore_errors=True)
        super().tearDown()

    def _spawned_pids(self):
        if not self.spawn_log.exists():
            return []
        return [int(l.split()[1]) for l in self.spawn_log.read_text().splitlines()]

    def _pid_alive(self, pid):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        return True

    def make_supervised_adapter(self, **extra):
        extra.setdefault("socket_path", str(self.sock_path))
        extra.setdefault("backoff_base", 0.1)
        extra.setdefault("backoff_max", 0.4)
        extra.setdefault("connect_timeout", 3.0)
        return make_adapter(**extra)

    async def _wait_for(self, predicate, timeout=5.0, what="condition"):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            await asyncio.sleep(0.02)
        self.fail(f"timed out waiting for {what}")

    def spawn_daemon_directly(self):
        proc = subprocess.Popen(
            [sys.executable, FAKE_DAEMON, "--socket", str(self.sock_path)],
            stdin=subprocess.DEVNULL,
        )
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if self.sock_path.exists():
                s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                try:
                    s.connect(str(self.sock_path))
                    s.close()
                    return proc
                except OSError:
                    s.close()
            time.sleep(0.02)
        raise AssertionError("fake daemon never came up")


class TestSupervision(SupervisionTestCase):
    async def test_send_roundtrip_spawning_the_daemon(self):
        """No daemon up: the adapter spawns one, subscribes, becomes ready,
        and replies go out as the ``say`` primitive over the socket.
        disconnect() leaves the shared daemon (and its bot) RUNNING."""
        say_log = self.tmp / "say.log"
        os.environ["FAKE_DAEMON_SAY_LOG"] = str(say_log)
        adapter = self.make_supervised_adapter()
        try:
            self.assertTrue(await adapter.connect())
            await self._wait_for(lambda: adapter._daemon_ready, what="daemon ready")
            result = await adapter.send("minecraft", "on it — heading to the forest")
            self.assertTrue(result.success, result.error)
            await self._wait_for(
                lambda: say_log.exists() and say_log.read_text().strip() != "",
                what="say line")
            obj = json.loads(say_log.read_text().strip().splitlines()[0])
            self.assertEqual(obj.get("method"), "say")
            self.assertEqual(obj.get("params"), {"message": "on it — heading to the forest"})
            self.assertIn("id", obj)
        finally:
            await adapter.disconnect()
        pids = self._spawned_pids()
        self.assertEqual(len(pids), 1, "adapter spawned more than one daemon")
        self.assertTrue(self._pid_alive(pids[0]),
                        "disconnect() killed the shared daemon")

    async def test_connects_to_existing_daemon_without_spawning(self):
        """A daemon somebody else started (mc-agent, another gateway run) is
        reused as-is — even with no daemon_script configured at all."""
        daemon = self.spawn_daemon_directly()
        try:
            adapter = self.make_supervised_adapter(daemon_script=None)
            try:
                self.assertTrue(await adapter.connect())
                await self._wait_for(lambda: adapter._daemon_ready, what="daemon ready")
                result = await adapter.send("minecraft", "hello")
                self.assertTrue(result.success, result.error)
            finally:
                await adapter.disconnect()
            # The only spawn on record is the one this test did manually.
            self.assertEqual(self._spawned_pids(), [daemon.pid],
                             "adapter spawned a daemon anyway")
            self.assertIsNone(daemon.poll(), "shared daemon did not survive")
        finally:
            daemon.kill()
            daemon.wait()

    async def test_chat_pushes_dispatch_through_the_gate(self):
        """The adapter must subscribe to chat and turn pushed chat events
        into inbound Hermes messages — trigger-prefix gate still applied.
        (The fake daemon only pushes chat AFTER a subscribe arrives, so this
        also proves the subscribe request is sent.)"""
        os.environ["FAKE_DAEMON_CHAT"] = json.dumps([
            {"event": "chat", "username": "steve",
             "message": "hermes get wood", "timestamp": 1787164341.3},
            {"event": "chat", "username": "steve",
             "message": "unprefixed chatter", "timestamp": 1787164342.0},
        ])
        adapter = self.make_supervised_adapter()
        events = []

        async def record(event):
            events.append(event)

        adapter.handle_message = record
        try:
            self.assertTrue(await adapter.connect())
            await self._wait_for(lambda: len(events) >= 1, what="chat dispatch")
            # Give the unprefixed line a moment to (wrongly) dispatch.
            await asyncio.sleep(0.2)
        finally:
            await adapter.disconnect()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].text, "get wood")
        self.assertEqual(events[0].source.user_id, "steve")

    async def test_send_fails_retryable_before_ready(self):
        adapter = self.make_supervised_adapter()
        result = await adapter.send("minecraft", "hello")
        self.assertFalse(result.success)
        self.assertTrue(result.retryable)

    async def test_downed_server_reconnects_are_backoff_throttled(self):
        """The Minecraft server being down means the daemon exits non-zero
        immediately (here: before even binding).  The adapter must keep
        trying — spawn, bounded connect wait, backoff — without a storm."""
        os.environ["FAKE_DAEMON_MODE"] = "crash"
        adapter = self.make_supervised_adapter(
            backoff_base=0.1, backoff_max=0.4, connect_timeout=0.2)
        try:
            self.assertTrue(await adapter.connect())
            await asyncio.sleep(1.5)
        finally:
            await adapter.disconnect()
        spawns = self._spawned_pids()
        # It must retry (supervision works) ...
        self.assertGreaterEqual(len(spawns), 2, "daemon spawn was never retried")
        # ... but bounded connect waits + exponential backoff must throttle.
        self.assertLessEqual(len(spawns), 8, f"spawn storm: {len(spawns)} spawns in 1.5s")
        count_after = len(spawns)
        await asyncio.sleep(0.4)
        self.assertEqual(len(self._spawned_pids()), count_after,
                         "daemon respawned after disconnect()")

    async def test_daemon_death_then_recovery(self):
        """Daemon exits non-zero mid-session (kick/server restart); the
        supervisor reconnects, respawning the daemon since nothing listens."""
        adapter = self.make_supervised_adapter(backoff_base=0.05, backoff_max=0.2)
        try:
            self.assertTrue(await adapter.connect())
            await self._wait_for(lambda: adapter._daemon_ready, what="daemon ready")
            first_pids = self._spawned_pids()
            self.assertEqual(len(first_pids), 1)
            # Ask the fake daemon to die (simulated kick/disconnect).
            await adapter.send("minecraft", "__exit__")
            await self._wait_for(
                lambda: adapter._daemon_ready and len(self._spawned_pids()) >= 2,
                what="daemon respawn")
            result = await adapter.send("minecraft", "back online")
            self.assertTrue(result.success, result.error)
        finally:
            await adapter.disconnect()

    async def test_connect_fails_on_missing_daemon_script(self):
        adapter = self.make_supervised_adapter(daemon_script="/nonexistent/index.mjs")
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
        # The socket path has a sane default, so nothing is hard-required.
        self.assertEqual(entry.required_env, [])
        # Dynamic Platform enum member resolves once registered
        self.assertEqual(Platform("minecraft").value, "minecraft")
        self.assertIs(Platform("minecraft"), Platform("minecraft"))
        # The factory builds a working adapter from a PlatformConfig
        adapter = entry.adapter_factory(PlatformConfig(
            enabled=True,
            extra={"socket_path": "/tmp/x.sock", "daemon_script": FAKE_DAEMON,
                   "node_bin": sys.executable},
        ))
        self.assertEqual(adapter.name, "Minecraft")
        self.assertTrue(adapter.splits_long_messages)

    def test_plugin_yaml_parses(self):
        import yaml
        data = yaml.safe_load((PLUGIN_DIR / "plugin.yaml").read_text())
        self.assertEqual(data["kind"], "platform")
        self.assertEqual(data["name"], "minecraft-platform")
        # relay_script / MINECRAFT_RELAY_SCRIPT are gone: the daemon socket
        # has a default, so no env var is hard-required any more.
        self.assertEqual(data.get("requires_env") or [], [])
        self.assertNotIn("RELAY", json.dumps(data))
        optional_names = [e["name"] for e in data["optional_env"]]
        self.assertIn("MC_LEAF_SOCKET", optional_names)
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
