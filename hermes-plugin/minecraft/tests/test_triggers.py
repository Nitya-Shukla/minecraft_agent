"""Tests for triggers.py: the trigger-prefix gate.

Pure functions, no I/O -- carried over from the previous implementation
essentially verbatim (the old test-suite pattern already established these
cases), split into their own module since ``platform.py``'s only job is
what a chat line means to Hermes, not how a prefix is parsed.
"""
import unittest

from pkgload import load_submodule

triggers = load_submodule("triggers")


class TestParseTriggerPrefixes(unittest.TestCase):
    def test_defaults(self):
        self.assertEqual(triggers.parse_trigger_prefixes(None), list(triggers.DEFAULT_TRIGGER_PREFIXES))
        # Blank / invalid values fall back to defaults (never silently open).
        self.assertEqual(triggers.parse_trigger_prefixes(""), list(triggers.DEFAULT_TRIGGER_PREFIXES))
        self.assertEqual(triggers.parse_trigger_prefixes(42), list(triggers.DEFAULT_TRIGGER_PREFIXES))

    def test_star_disables_requirement(self):
        self.assertIsNone(triggers.parse_trigger_prefixes("*"))
        self.assertIsNone(triggers.parse_trigger_prefixes(["hermes", "*"]))

    def test_custom_values(self):
        self.assertEqual(triggers.parse_trigger_prefixes("bot , @"), ["bot", "@"])
        self.assertEqual(triggers.parse_trigger_prefixes(["!"]), ["!"])


class TestMatchTrigger(unittest.TestCase):
    def test_match_word_prefix(self):
        prefixes = ["hermes", "!"]
        m = triggers.match_trigger
        self.assertEqual(m("hermes get me wood", prefixes), "get me wood")
        self.assertEqual(m("Hermes, come here", prefixes), "come here")
        self.assertEqual(m("HERMES: help", prefixes), "help")
        self.assertEqual(m("!mine stone", prefixes), "mine stone")
        self.assertEqual(m("  hermes   dig down  ", prefixes), "dig down")

    def test_no_match(self):
        prefixes = ["hermes", "!"]
        m = triggers.match_trigger
        self.assertIsNone(m("what a nice day", prefixes))
        self.assertIsNone(m("hermesburg is a city", prefixes))  # word boundary
        self.assertIsNone(m("hermes", prefixes))  # bare prefix, nothing to answer
        self.assertIsNone(m("", prefixes))
        self.assertIsNone(m("   ", prefixes))
        self.assertIsNone(m(None, prefixes))

    def test_prefix_disabled(self):
        m = triggers.match_trigger
        self.assertEqual(m("any old chatter", None), "any old chatter")
        self.assertIsNone(m("   ", None))


if __name__ == "__main__":
    unittest.main()
