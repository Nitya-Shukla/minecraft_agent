"""Tests for supervisor.py: the reconnecting connection supervisor.

Two kinds of test, per the brief:

1. Pure: ``compute_backoff_delay`` bounded + jittered, checked directly with
   no sleeping at all (the actual guarantee the brief asks for -- "never
   exceeds the configured max" -- is a property of the function, not of how
   long a test waits).
2. Integration: a real ``ConnectionSupervisor`` against a real Unix socket
   (``fake_chat_server.FakeChatServer``), with tiny injected backoff values
   so the test runs in a fraction of a second rather than real minutes.
"""
import asyncio
import shutil
import tempfile
import unittest
from pathlib import Path

from fake_chat_server import FakeChatServer
from pkgload import load_submodule

supervisor = load_submodule("supervisor")


async def _noop_on_event(obj):
    return None


class TestComputeBackoffDelay(unittest.TestCase):
    def test_first_failure_is_base_delay_before_jitter(self):
        delay = supervisor.compute_backoff_delay(1, base=1.0, max_delay=30.0, jitter=lambda a, b: 1.0)
        self.assertEqual(delay, 1.0)

    def test_doubles_each_failure_before_capping(self):
        no_jitter = lambda a, b: 1.0  # noqa: E731
        self.assertEqual(supervisor.compute_backoff_delay(1, base=1.0, max_delay=30.0, jitter=no_jitter), 1.0)
        self.assertEqual(supervisor.compute_backoff_delay(2, base=1.0, max_delay=30.0, jitter=no_jitter), 2.0)
        self.assertEqual(supervisor.compute_backoff_delay(3, base=1.0, max_delay=30.0, jitter=no_jitter), 4.0)
        self.assertEqual(supervisor.compute_backoff_delay(4, base=1.0, max_delay=30.0, jitter=no_jitter), 8.0)

    def test_never_exceeds_max_even_with_jitter_above_one(self):
        """The brief requires the delay to be BOUNDED -- capping the
        pre-jitter exponential and then multiplying by a >1x jitter factor
        would let the final delay overshoot the configured max. The cap
        must apply AFTER jitter."""
        jitter_high = lambda a, b: 1.2  # noqa: E731
        for failures in range(1, 30):
            delay = supervisor.compute_backoff_delay(failures, base=1.0, max_delay=30.0, jitter=jitter_high)
            self.assertLessEqual(delay, 30.0, f"failures={failures}")

    def test_jitter_is_actually_applied(self):
        """Real random.uniform jitter across many samples at a fixed
        failure count must produce more than one distinct value -- a
        constant/no-op jitter function would fail this."""
        samples = {
            round(supervisor.compute_backoff_delay(5, base=1.0, max_delay=30.0), 6)
            for _ in range(50)
        }
        self.assertGreater(len(samples), 1)

    def test_delay_is_always_positive(self):
        delay = supervisor.compute_backoff_delay(1, base=1.0, max_delay=30.0)
        self.assertGreater(delay, 0.0)


class SupervisorTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mcs-"))
        self.sock_path = str(self.tmp / "chat.sock")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)


class TestConnectionSupervisor(SupervisorTestCase):
    async def test_dispatches_events_from_a_live_server(self):
        server = FakeChatServer(self.sock_path)
        server.start()
        events = []

        async def on_event(obj):
            events.append(obj)

        sup = supervisor.ConnectionSupervisor(self.sock_path, on_event, backoff_base=0.01, backoff_max=0.05)
        await sup.start()
        try:
            deadline = asyncio.get_event_loop().time() + 5.0
            while not events and asyncio.get_event_loop().time() < deadline:
                await asyncio.sleep(0.02)
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]["event"], "ready")
            self.assertTrue(sup.is_connected)
            self.assertEqual(sup.username, "mc_agent")

            server.broadcast({"event": "chat", "username": "steve", "message": "hi", "timestamp": 1.0})
            while len(events) < 2 and asyncio.get_event_loop().time() < deadline:
                await asyncio.sleep(0.02)
            self.assertEqual(events[1]["event"], "chat")
        finally:
            await sup.stop()
            server.stop()

    async def test_send_say_round_trips_to_the_server(self):
        server = FakeChatServer(self.sock_path)
        server.start()
        sup = supervisor.ConnectionSupervisor(self.sock_path, _noop_on_event, backoff_base=0.01, backoff_max=0.05)
        await sup.start()
        try:
            deadline = asyncio.get_event_loop().time() + 5.0
            while not sup.is_connected and asyncio.get_event_loop().time() < deadline:
                await asyncio.sleep(0.02)
            ok = sup.send_say("on it")
            self.assertTrue(ok)
            while not server.say_lines and asyncio.get_event_loop().time() < deadline:
                await asyncio.sleep(0.02)
            self.assertEqual(server.say_lines, [{"type": "say", "message": "on it"}])
        finally:
            await sup.stop()
            server.stop()

    async def test_send_say_fails_before_any_connection(self):
        sup = supervisor.ConnectionSupervisor(self.sock_path, _noop_on_event, backoff_base=0.01, backoff_max=0.05)
        # No server listening at all, and start() hasn't even run.
        self.assertFalse(sup.is_connected)
        self.assertFalse(sup.send_say("too soon"))

    async def test_reconnects_with_bounded_backoff_when_nothing_listens(self):
        """No server at all: the supervisor must keep retrying (not give up
        after one failure) but must not storm -- with a tiny max delay, it
        should attempt more than once but not hundreds of times in a
        fraction of a second."""
        attempts = []

        sup = supervisor.ConnectionSupervisor(
            self.sock_path, _noop_on_event, backoff_base=0.01, backoff_max=0.03,
        )

        async def counting_connect():
            attempts.append(1)
            raise ConnectionError("nobody home")

        sup._open_connection = counting_connect  # inject: skip the real socket entirely
        await sup.start()
        try:
            await asyncio.sleep(0.5)
        finally:
            await sup.stop()
        # At 0.01-0.03s per retry, half a second allows roughly 15-50 tries;
        # assert it retried more than once (proves the loop works) and
        # nowhere near an unthrottled busy-loop's thousands of attempts.
        self.assertGreater(len(attempts), 1)
        self.assertLess(len(attempts), 500)

    async def test_malformed_event_does_not_kill_the_session(self):
        """A push the protocol layer can't parse must not surface as an
        event, and must not stop later, well-formed events from arriving."""
        server = FakeChatServer(self.sock_path)
        server.start()
        events = []

        async def on_event(obj):
            events.append(obj)

        sup = supervisor.ConnectionSupervisor(self.sock_path, on_event, backoff_base=0.01, backoff_max=0.05)
        await sup.start()
        try:
            deadline = asyncio.get_event_loop().time() + 5.0
            while not events and asyncio.get_event_loop().time() < deadline:
                await asyncio.sleep(0.02)
            server.broadcast_raw("not json")
            server.broadcast({"event": "chat", "username": "a", "message": "still works", "timestamp": 1.0})
            while len(events) < 2 and asyncio.get_event_loop().time() < deadline:
                await asyncio.sleep(0.02)
            self.assertEqual(len(events), 2)
            self.assertEqual(events[1]["message"], "still works")
        finally:
            await sup.stop()
            server.stop()


if __name__ == "__main__":
    unittest.main()
