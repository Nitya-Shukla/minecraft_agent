"""Tests for registration.py and plugin.yaml: the real Hermes plugin-loading
path end to end -- loaded exactly as ``hermes_cli/plugins.py``'s
``PluginManager`` loads any user plugin (``pkgload.load_real_package``
mirrors ``_load_directory_module`` exactly), not a simplification of it.
"""
import unittest

from pkgload import load_real_package, PLUGIN_DIR


class TestRegisterWithRealPluginContext(unittest.TestCase):
    def test_register_with_real_plugin_context(self):
        from hermes_cli.plugins import PluginContext, PluginManager, PluginManifest
        from gateway.platform_registry import platform_registry
        from gateway.config import Platform, PlatformConfig

        real_pkg = load_real_package()
        manifest = PluginManifest(
            name="minecraft-platform", kind="platform",
            source="user", path=str(PLUGIN_DIR), key="minecraft-platform",
        )
        ctx = PluginContext(manifest, PluginManager())
        real_pkg.register(ctx)

        entry = platform_registry.get("minecraft")
        self.assertIsNotNone(entry)
        self.assertEqual(entry.label, "Minecraft")
        self.assertEqual(entry.allowed_users_env, "MINECRAFT_ALLOWED_USERS")
        self.assertEqual(entry.allow_all_env, "MINECRAFT_ALLOW_ALL_USERS")
        self.assertIn("plain", entry.platform_hint.lower())
        self.assertFalse(entry.allow_update_command)
        # The socket path has a sane default, so nothing is hard-required.
        self.assertEqual(entry.required_env, [])
        # Dynamic Platform enum member resolves once registered.
        self.assertEqual(Platform("minecraft").value, "minecraft")
        self.assertIs(Platform("minecraft"), Platform("minecraft"))

        # The factory builds a working adapter from a PlatformConfig.
        adapter = entry.adapter_factory(PlatformConfig(
            enabled=True, extra={"socket_path": "/tmp/x.sock"},
        ))
        self.assertEqual(adapter.name, "Minecraft")
        self.assertTrue(adapter.splits_long_messages)
        self.assertFalse(adapter.supports_code_blocks)


class TestPluginYaml(unittest.TestCase):
    def test_plugin_yaml_parses(self):
        import yaml
        data = yaml.safe_load((PLUGIN_DIR / "plugin.yaml").read_text())
        self.assertEqual(data["kind"], "platform")
        self.assertEqual(data["name"], "minecraft-platform")
        # No daemon-spawn config survives from the old adapter: nothing is
        # hard-required, and there is no daemon_script/node_bin knob left.
        self.assertEqual(data.get("requires_env") or [], [])
        self.assertNotIn("daemon", str(data).lower())
        optional_names = [e["name"] for e in data["optional_env"]]
        self.assertIn("MC_CHAT_SOCKET", optional_names)
        self.assertTrue(all("name" in e and "description" in e for e in data["optional_env"]))


class TestManifestDiscovery(unittest.TestCase):
    def test_manifest_discoverable_by_plugin_manager(self):
        """The real scanner parses this directory as a platform plugin."""
        from hermes_cli.plugins import PluginManager
        pm = PluginManager()
        manifests = pm._scan_directory(PLUGIN_DIR.parent, source="user")
        ours = [m for m in manifests if m.name == "minecraft-platform"]
        self.assertEqual(len(ours), 1)
        self.assertEqual(ours[0].kind, "platform")
        # For a flat plugin the enable key is the manifest name -- this is
        # what must appear in config.yaml's plugins.enabled.
        self.assertEqual(ours[0].key or ours[0].name, "minecraft-platform")


if __name__ == "__main__":
    unittest.main()
