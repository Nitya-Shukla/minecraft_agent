import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

from mc_agent.leaf_client import LeafClient, LeafTimeoutError, LeafError

# Mirrors the real mc-leaf: each request is dispatched on its own thread
# WITHOUT waiting for earlier ones, so requests run concurrently and
# responses can return out of order. "slow" sleeps params["s"] seconds
# (default 5); "boom" kills the whole process (os._exit -- SystemExit would
# only kill the handler thread); "stale_then_echo" first emits a response
# for an id that was never requested (simulating a late/stale response for
# a request whose slot is gone) before answering for real.
FAKE_LEAF = textwrap.dedent("""
    import sys, json, os, threading, time
    marker_path = sys.argv[1] if len(sys.argv) > 1 else None
    if marker_path:
        with open(marker_path, "a") as f:
            f.write(str(os.getpid()) + "\\n")
    out_lock = threading.Lock()
    def reply(obj):
        with out_lock:
            sys.stdout.write(json.dumps(obj) + "\\n")
            sys.stdout.flush()
    def handle(msg):
        if msg["method"] == "slow":
            time.sleep(msg["params"].get("s", 5))
        if msg["method"] == "boom":
            os._exit(1)
        if msg["method"] == "stale_then_echo":
            reply({"id": 999999, "result": {"stale": True}})
        reply({"id": msg["id"], "result": {"echo": msg["params"]}})
    for line in sys.stdin:
        msg = json.loads(line)
        threading.Thread(target=handle, args=(msg,), daemon=True).start()
""")

@pytest.fixture
def fake_leaf_dir(tmp_path):
    script = tmp_path / "index.py"
    script.write_text(FAKE_LEAF)
    return tmp_path, script

@pytest.fixture
def fake_leaf_dir_marker(tmp_path):
    script = tmp_path / "index.py"
    script.write_text(FAKE_LEAF)
    marker = tmp_path / "marker.log"
    return tmp_path, script, marker

def test_call_returns_result(fake_leaf_dir):
    leaf_dir, script = fake_leaf_dir
    client = LeafClient(leaf_dir, command=[sys.executable, str(script)])
    client.start()
    result = client.call("echo", {"x": 1}, timeout=5)
    assert result == {"echo": {"x": 1}}
    client.stop()

def test_call_times_out(fake_leaf_dir):
    leaf_dir, script = fake_leaf_dir
    client = LeafClient(leaf_dir, command=[sys.executable, str(script)])
    client.start()
    with pytest.raises(LeafTimeoutError):
        client.call("slow", {}, timeout=1)
    client.stop()

def test_crash_raises_leaf_error_and_respawns(fake_leaf_dir):
    leaf_dir, script = fake_leaf_dir
    client = LeafClient(leaf_dir, command=[sys.executable, str(script)])
    client.start()
    with pytest.raises(LeafError):
        client.call("boom", {}, timeout=5)
    # after a crash, the client should respawn transparently on the next call
    result = client.call("echo", {"y": 2}, timeout=5)
    assert result == {"echo": {"y": 2}}
    client.stop()

def test_timeout_respawns_process_on_next_call(fake_leaf_dir):
    """A timeout on a stuck-but-alive process must trigger a respawn, same
    as a crash. Reproduces bug #2: previously only the crash branch called
    stop(), so a merely-stuck process (not exited) survived and was reused
    on the next call.
    """
    leaf_dir, script = fake_leaf_dir
    client = LeafClient(leaf_dir, command=[sys.executable, str(script)])
    client.start()
    old_pid = client._proc.pid

    with pytest.raises(LeafTimeoutError):
        client.call("slow", {}, timeout=1)

    # After a timeout, the client must have torn down the stuck process
    # rather than leaving it running for reuse.
    assert client._proc is None

    result = client.call("echo", {"z": 3}, timeout=5)
    assert result == {"echo": {"z": 3}}
    new_pid = client._proc.pid
    assert new_pid != old_pid, "expected a freshly spawned process after a timeout"
    client.stop()

def test_concurrent_calls_after_crash_respawn_exactly_once(fake_leaf_dir_marker):
    """Two threads racing into call() right after the process has died must
    not both spawn a replacement. Reproduces bug #3 (TOCTOU on respawn) and
    bug #4 (unsynchronized writes): without the lock covering the
    liveness-check + respawn + write, both threads could see the dead
    process and each call start(), orphaning one of the two children, or
    interleave their writes on the same pipe.
    """
    leaf_dir, script, marker = fake_leaf_dir_marker
    client = LeafClient(leaf_dir, command=[sys.executable, str(script), str(marker)])
    client.start()

    with pytest.raises(LeafError):
        client.call("boom", {}, timeout=5)
    assert client._proc is None

    lines_before = marker.read_text().strip().splitlines()
    assert len(lines_before) == 1  # only the initial start()

    barrier = threading.Barrier(2)
    results: list = []
    errors: list = []

    def worker(n: int) -> None:
        barrier.wait()
        try:
            results.append(client.call("echo", {"n": n}, timeout=5))
        except Exception as exc:  # pragma: no cover - failure path reported via assert
            errors.append(exc)

    t1 = threading.Thread(target=worker, args=(1,))
    t2 = threading.Thread(target=worker, args=(2,))
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    assert not errors, f"unexpected errors from concurrent calls: {errors}"
    assert len(results) == 2

    lines_after = marker.read_text().strip().splitlines()
    # Exactly one respawn across both concurrent callers, not two.
    assert len(lines_after) == 2
    client.stop()

def test_write_failure_raises_leaf_error_and_does_not_leak_pending(fake_leaf_dir):
    """A broken stdin pipe must surface as LeafError (not a raw
    BrokenPipeError/OSError) and must not leave a dangling entry in the
    pending-call table. Reproduces bug #1: the original write sat outside
    any try/except and outside the lock.
    """
    leaf_dir, script = fake_leaf_dir
    client = LeafClient(leaf_dir, command=[sys.executable, str(script)])
    client.start()

    class BrokenStdin:
        def write(self, data: str) -> None:
            raise BrokenPipeError("simulated broken pipe")

        def flush(self) -> None:
            pass

    # Simulate the process's stdin pipe breaking while the process object
    # itself still looks alive (poll() is None), which is exactly the
    # window the unprotected write() used to crash on.
    client._proc.stdin = BrokenStdin()

    with pytest.raises(LeafError):
        client.call("echo", {"a": 1}, timeout=5)

    assert client._pending == {}, "pending call entry leaked after write failure"
    client.stop()

def test_slow_call_does_not_block_concurrent_fast_call(fake_leaf_dir):
    """THE transport property Reflex preemption depends on (spec section 4):
    a fast call() from one thread (a reflex tick, an abort) must complete
    while a multi-second call() from another thread (the Director's move_to)
    is still outstanding. If call()s were serialized behind a single lock,
    the fast call here would take ~3s instead of milliseconds.
    """
    leaf_dir, script = fake_leaf_dir
    client = LeafClient(leaf_dir, command=[sys.executable, str(script)])
    client.start()

    slow_done = threading.Event()
    slow_results: list = []

    def slow_worker() -> None:
        slow_results.append(client.call("slow", {"s": 3}, timeout=10))
        slow_done.set()

    t = threading.Thread(target=slow_worker)
    t.start()
    time.sleep(0.5)  # let the slow request actually get written and in flight

    started = time.monotonic()
    fast = client.call("echo", {"fast": 1}, timeout=5)
    elapsed = time.monotonic() - started

    assert fast == {"echo": {"fast": 1}}
    assert not slow_done.is_set(), "fast call must return while the slow call is still outstanding"
    assert elapsed < 2.0, f"fast call took {elapsed:.2f}s; it queued behind the slow one"

    t.join(timeout=10)
    assert slow_results == [{"echo": {"s": 3}}], "slow call must still complete correctly afterwards"
    client.stop()

def test_timeout_does_not_leak_pending_slot(fake_leaf_dir):
    leaf_dir, script = fake_leaf_dir
    client = LeafClient(leaf_dir, command=[sys.executable, str(script)])
    client.start()
    with pytest.raises(LeafTimeoutError):
        client.call("slow", {}, timeout=1)
    assert client._pending == {}, "timed-out call left its slot in the pending table"
    client.stop()

def test_response_for_unknown_id_is_discarded_without_corrupting_others(fake_leaf_dir):
    """A response whose id has no pending slot (e.g. it arrived after its
    request timed out and was cleaned up) must be dropped on the floor, not
    crash the reader thread or get delivered into some other request's slot.
    """
    leaf_dir, script = fake_leaf_dir
    client = LeafClient(leaf_dir, command=[sys.executable, str(script)])
    client.start()

    # The fake leaf answers id 999999 (never requested) first, then for real.
    result = client.call("stale_then_echo", {"q": 1}, timeout=5)
    assert result == {"echo": {"q": 1}}

    # The reader thread survived the unknown id and keeps routing correctly.
    assert client.call("echo", {"q": 2}, timeout=5) == {"echo": {"q": 2}}
    client.stop()

def test_stop_takes_the_lock(fake_leaf_dir):
    """Regression for the unlocked stop(): a concurrent caller inside the
    lock-protected respawn/write section must never observe a half-torn-down
    process. Deterministic white-box check: while the client lock is held,
    stop() must block instead of proceeding.
    """
    leaf_dir, script = fake_leaf_dir
    client = LeafClient(leaf_dir, command=[sys.executable, str(script)])
    client.start()

    client._lock.acquire()
    try:
        t = threading.Thread(target=client.stop)
        t.start()
        time.sleep(0.3)
        assert t.is_alive(), "stop() proceeded without taking the client lock"
        assert client._proc is not None, "stop() tore down the process while the lock was held"
    finally:
        client._lock.release()
    t.join(timeout=5)
    assert not t.is_alive()
    assert client._proc is None

def test_concurrent_stop_during_timed_out_call_raises_timeout_not_attribute_error(fake_leaf_dir):
    """Regression: after q.get() timed out, the cleanup path dereferenced
    self._proc.poll(); if another thread had stop()ped in the meantime,
    self._proc was None and the caller got AttributeError instead of
    LeafTimeoutError.
    """
    leaf_dir, script = fake_leaf_dir
    client = LeafClient(leaf_dir, command=[sys.executable, str(script)])
    client.start()

    raised: list = []

    def slow_worker() -> None:
        try:
            client.call("slow", {}, timeout=2)
        except Exception as exc:
            raised.append(exc)

    t = threading.Thread(target=slow_worker)
    t.start()
    time.sleep(0.5)  # slow call is in flight and waiting on its slot
    client.stop()    # concurrent teardown: self._proc becomes None
    t.join(timeout=10)

    assert len(raised) == 1
    assert isinstance(raised[0], LeafTimeoutError), (
        f"expected LeafTimeoutError, got {type(raised[0]).__name__}: {raised[0]}"
    )

def test_timeout_does_not_kill_a_process_respawned_by_another_thread(fake_leaf_dir_marker):
    """The timed-out call's teardown must only stop the process it actually
    wrote to. If another thread already tore it down and respawned a fresh
    one, the timeout cleanup must leave that fresh process alone.
    """
    leaf_dir, script, marker = fake_leaf_dir_marker
    client = LeafClient(leaf_dir, command=[sys.executable, str(script), str(marker)])
    client.start()

    def slow_worker() -> None:
        with pytest.raises(LeafTimeoutError):
            client.call("slow", {}, timeout=2)

    t = threading.Thread(target=slow_worker)
    t.start()
    time.sleep(0.5)
    # Another thread tears down and triggers a respawn while the slow call waits.
    client.stop()
    assert client.call("echo", {"n": 1}, timeout=5) == {"echo": {"n": 1}}
    fresh_proc = client._proc
    assert fresh_proc is not None

    t.join(timeout=10)
    # The slow call timed out, but the freshly respawned process survived it.
    assert client._proc is fresh_proc
    assert fresh_proc.poll() is None, "timeout cleanup killed a process it did not own"
    assert client.call("echo", {"n": 2}, timeout=5) == {"echo": {"n": 2}}
    client.stop()
