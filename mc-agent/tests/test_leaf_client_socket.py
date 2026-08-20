"""LeafClient's Unix-socket transport, against the fake daemon
(tests/fake_leaf_daemon.py) speaking the pinned mc-leaf socket protocol.

The stdio transport keeps its own suite (test_leaf_client.py); everything
here is what changes when the leaf becomes a long-lived SHARED daemon:
connect instead of spawn, spawn-if-absent with a bounded race, pushes routed
to a callback, and close() that disconnects without killing the shared bot.

Socket files live in a short tempfile.mkdtemp() dir, not pytest's tmp_path:
AF_UNIX paths are limited to ~108 bytes and pytest's nested tmp dirs can
exceed that.
"""
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

from mc_agent.leaf_client import LeafClient, LeafError, LeafTimeoutError

FAKE_DAEMON = str(Path(__file__).resolve().parent / "fake_leaf_daemon.py")


@pytest.fixture
def sock_env():
    """(dir, socket_path, marker_path) in a short-lived short-named tempdir;
    kills every daemon pid recorded in the marker on teardown."""
    d = Path(tempfile.mkdtemp(prefix="mcleaf-"))
    sock_path = d / "leaf.sock"
    marker = d / "spawns.log"
    try:
        yield d, sock_path, marker
    finally:
        if marker.exists():
            for line in marker.read_text().splitlines():
                try:
                    os.kill(int(line), signal.SIGKILL)
                except (ValueError, ProcessLookupError, PermissionError):
                    pass
        shutil.rmtree(d, ignore_errors=True)


def make_client(sock_path: Path, marker: Path, **kwargs) -> LeafClient:
    kwargs.setdefault("connect_timeout", 5.0)
    return LeafClient(
        sock_path.parent,
        command=[sys.executable, FAKE_DAEMON, str(marker)],
        socket_path=sock_path,
        **kwargs,
    )


def spawn_daemon_directly(sock_path: Path, marker: Path) -> subprocess.Popen:
    proc = subprocess.Popen(
        [sys.executable, FAKE_DAEMON, str(marker), "--socket", str(sock_path)],
        stdin=subprocess.DEVNULL,
    )
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if sock_path.exists():
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                s.connect(str(sock_path))
                s.close()
                return proc
            except OSError:
                s.close()
        time.sleep(0.02)
    raise AssertionError("fake daemon never came up")


def marker_pids(marker: Path) -> list[int]:
    if not marker.exists():
        return []
    return [int(l) for l in marker.read_text().split()]


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_connects_to_existing_daemon_without_spawning(sock_env):
    d, sock_path, marker = sock_env
    daemon = spawn_daemon_directly(sock_path, marker)
    client = make_client(sock_path, marker)
    client.start()
    assert client.call("echo", {"x": 1}, timeout=5) == {"echo": {"x": 1}}
    client.close()
    # Only the directly spawned daemon exists: the client spawned nothing.
    assert len(marker_pids(marker)) == 1
    assert daemon.poll() is None, "client killed the shared daemon"


def test_spawns_daemon_when_socket_absent(sock_env):
    d, sock_path, marker = sock_env
    client = make_client(sock_path, marker)
    client.start()
    assert client.call("echo", {"y": 2}, timeout=5) == {"echo": {"y": 2}}
    assert len(marker_pids(marker)) == 1
    client.close()


def test_stale_socket_file_is_recovered(sock_env):
    """A socket FILE with nothing listening (daemon crashed without cleanup)
    must not deadlock the client: it spawns a daemon, which removes the stale
    file, and the client's bounded connect-retry then succeeds."""
    d, sock_path, marker = sock_env
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.bind(str(sock_path))
    s.close()  # file remains, nothing listening
    assert sock_path.exists()

    client = make_client(sock_path, marker)
    client.start()
    assert client.call("echo", {"z": 3}, timeout=5) == {"echo": {"z": 3}}
    assert len(marker_pids(marker)) == 1
    client.close()


def test_connect_failure_is_bounded_and_raises_leaf_error(sock_env):
    """When the daemon cannot come up at all (spawn command is broken), the
    bounded connect-retry must give up with a clear LeafError, not hang."""
    d, sock_path, marker = sock_env
    client = LeafClient(
        d,
        command=[sys.executable, "-c", "import sys; sys.exit(1)"],
        socket_path=sock_path,
        connect_timeout=1.0,
    )
    started = time.monotonic()
    with pytest.raises(LeafError):
        client.start()
    assert time.monotonic() - started < 5.0


def test_close_disconnects_but_daemon_survives(sock_env):
    """THE inversion of the old ghost-bot rule: the daemon (and its bot) is
    shared and deliberately outlives clients. close() latches this client
    shut but must never kill the daemon -- a second client connects to the
    same daemon afterwards without spawning anything."""
    d, sock_path, marker = sock_env
    client = make_client(sock_path, marker)
    client.start()
    assert client.call("pid", {}, timeout=5)["pid"] == marker_pids(marker)[0]
    client.close()

    daemon_pid = marker_pids(marker)[0]
    assert pid_alive(daemon_pid), "close() killed the shared daemon"

    # The latch still holds for THIS client...
    with pytest.raises(LeafError, match="clos"):
        client.call("echo", {}, timeout=5)

    # ...while a fresh client reuses the still-running daemon (no new spawn).
    client2 = make_client(sock_path, marker)
    client2.start()
    assert client2.call("pid", {}, timeout=5)["pid"] == daemon_pid
    assert len(marker_pids(marker)) == 1
    client2.close()
    assert pid_alive(daemon_pid)


def test_racing_clients_share_one_daemon(sock_env):
    """Two clients starting concurrently with no daemon up: both may spawn,
    but the daemon refuses to bind over a live socket, so exactly one wins
    -- and BOTH clients must treat that as success and connect to it."""
    d, sock_path, marker = sock_env
    clients = [make_client(sock_path, marker) for _ in range(2)]
    barrier = threading.Barrier(2)
    pids: list[int] = []
    errors: list[Exception] = []

    def worker(c: LeafClient) -> None:
        barrier.wait()
        try:
            c.start()
            pids.append(c.call("pid", {}, timeout=5)["pid"])
        except Exception as exc:  # pragma: no cover - reported via assert
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(c,)) for c in clients]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)

    assert not errors, f"racing clients failed: {errors}"
    assert len(pids) == 2 and pids[0] == pids[1], (
        f"clients ended up on different daemons: {pids}"
    )
    for c in clients:
        c.close()
    assert pid_alive(pids[0]), "a losing spawn took the winning daemon down"


def test_pushes_are_routed_to_on_event_not_into_pending(sock_env):
    """Daemon pushes (no id, an ``event`` key) must reach the on_event
    callback and never be confused with a response -- including while a
    request is in flight."""
    d, sock_path, marker = sock_env
    events: list[dict] = []
    client = make_client(sock_path, marker, on_event=events.append)
    client.start()

    assert client.call("subscribe", {"events": ["chat"]}, timeout=5) == {
        "subscribed": ["chat"]
    }
    result = client.call(
        "emit_chat", {"username": "steve", "message": "hermes hi"}, timeout=5
    )
    assert result == {"emitted": 1}

    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if any(e.get("event") == "chat" for e in events):
            break
        time.sleep(0.02)
    chat = [e for e in events if e.get("event") == "chat"]
    assert chat and chat[0]["username"] == "steve" and chat[0]["message"] == "hermes hi"
    # The connect-time ready push arrived through the same path.
    assert any(e.get("event") == "ready" for e in events)
    assert client._pending == {}, "a push leaked into the pending-response table"
    client.close()


def test_daemon_death_fails_waiters_and_respawns_on_next_call(sock_env):
    d, sock_path, marker = sock_env
    client = make_client(sock_path, marker)
    client.start()
    with pytest.raises(LeafError):
        client.call("boom", {}, timeout=5)
    assert client.call("echo", {"a": 1}, timeout=5) == {"echo": {"a": 1}}
    assert len(marker_pids(marker)) == 2, "expected a fresh daemon spawn after death"
    client.close()


def test_stuck_owned_daemon_is_killed_and_replaced(sock_env):
    """The old guarantee, adapted: a daemon that ignores even the liveness probe
    is genuinely stuck. When THIS client spawned it (owns the handle), it may
    kill it so the next call gets a fresh one; the shared socket would
    otherwise keep accepting connections to a wedged process forever."""
    d, sock_path, marker = sock_env
    client = make_client(sock_path, marker, probe_timeout=0.5)
    client.start()
    old_pid = marker_pids(marker)[0]

    with pytest.raises(LeafTimeoutError):
        client.call("hang_hard", {}, timeout=1)

    assert client.call("echo", {"k": 1}, timeout=10) == {"echo": {"k": 1}}
    pids = marker_pids(marker)
    assert len(pids) == 2 and pids[1] != old_pid
    assert not pid_alive(old_pid), "stuck owned daemon was left running"
    client.close()


def test_stuck_unowned_daemon_is_killed_via_its_pidfile(sock_env):
    """A daemon that ignores even the liveness probe is wedged for EVERY
    client, not just the one that spawned it. The daemon writes its pid to
    <socket>.pid on bind (the pinned mc-leaf contract), so a client that
    merely connected -- or lost its Popen handle across a reconnect -- can
    still kill it instead of looping on doomed connections forever. The
    pidfile (which SIGKILL denies the daemon the chance to remove) is
    cleaned up by the killer."""
    d, sock_path, marker = sock_env
    daemon = spawn_daemon_directly(sock_path, marker)
    pid_path = Path(str(sock_path) + ".pid")
    assert pid_path.read_text().strip() == str(daemon.pid)
    client = make_client(sock_path, marker, probe_timeout=0.5)
    client.start()

    with pytest.raises(LeafTimeoutError):
        client.call("hang_hard", {}, timeout=1)

    daemon.wait(timeout=5)
    assert daemon.poll() is not None, "wedged daemon was left accepting doomed connections"
    assert not pid_path.exists(), "killer left the stale pidfile behind"

    # The next call spawns a healthy replacement.
    assert client.call("echo", {"k": 1}, timeout=10) == {"echo": {"k": 1}}
    assert len(marker_pids(marker)) == 2
    client.close()


def test_stuck_daemon_with_no_pidfile_is_only_disconnected(sock_env):
    """Graceful degradation: a wedged daemon that never wrote a pidfile (or
    whose pidfile is gone) cannot be identified, so the client only
    disconnects -- killing on a guess could hit a healthy process."""
    d, sock_path, marker = sock_env
    daemon = spawn_daemon_directly(sock_path, marker)
    Path(str(sock_path) + ".pid").unlink()
    client = make_client(sock_path, marker, probe_timeout=0.5)
    client.start()

    with pytest.raises(LeafTimeoutError):
        client.call("hang_hard", {}, timeout=1)

    assert daemon.poll() is None, "client killed a daemon it could not identify"
    client.close()
    assert daemon.poll() is None


def test_unparsable_pidfile_is_handled_gracefully(sock_env):
    """Garbage in the pidfile must never crash the timeout path or kill a
    random pid: the client disconnects and leaves the process alone."""
    d, sock_path, marker = sock_env
    daemon = spawn_daemon_directly(sock_path, marker)
    Path(str(sock_path) + ".pid").write_text("not-a-pid\n")
    client = make_client(sock_path, marker, probe_timeout=0.5)
    client.start()

    with pytest.raises(LeafTimeoutError):
        client.call("hang_hard", {}, timeout=1)

    assert daemon.poll() is None
    client.close()


def test_liveness_probe_is_side_effect_free_on_a_shared_daemon(sock_env):
    """The probe after a timed-out call used to send `abort`, which on a
    SHARED daemon cancels an in-flight actuator some other client issued.
    The probe is now a no-op `ping` (any reply -- including the daemon's
    unknown-method error envelope, since the real leaf has no ping method
    either -- proves the event loop is alive): a late reply must never abort
    someone else's action."""
    d, sock_path, marker = sock_env
    client = make_client(sock_path, marker, probe_timeout=2.0)
    client.start()

    with pytest.raises(LeafTimeoutError, match="left running"):
        client.call("slow", {"s": 3}, timeout=1)

    assert client.call("abort_count", {}, timeout=5) == {"aborts": 0}, (
        "the liveness probe sent an abort to a shared daemon"
    )
    client.close()


def test_slow_call_does_not_block_fast_call_over_socket(sock_env):
    """The reflex loop's transport property must hold on the socket transport
    too: a fast call completes while a slow one is outstanding."""
    d, sock_path, marker = sock_env
    client = make_client(sock_path, marker)
    client.start()

    slow_done = threading.Event()

    def slow_worker() -> None:
        client.call("slow", {"s": 3}, timeout=10)
        slow_done.set()

    t = threading.Thread(target=slow_worker)
    t.start()
    time.sleep(0.3)
    started = time.monotonic()
    assert client.call("get_world_state", {}, timeout=5)["position"]["y"] == 64
    assert time.monotonic() - started < 2.0
    assert not slow_done.is_set()
    t.join(timeout=10)
    client.close()
