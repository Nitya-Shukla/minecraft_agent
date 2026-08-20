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
    frozen = threading.Event()
    def reply(obj):
        with out_lock:
            sys.stdout.write(json.dumps(obj) + "\\n")
            sys.stdout.flush()
    def handle(msg):
        if frozen.is_set():
            return  # genuinely unresponsive: answers NOTHING, not even a probe
        if msg["method"] == "hang_hard":
            frozen.set()
            return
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

def test_timeout_on_genuinely_stuck_process_tears_it_down_and_respawns(fake_leaf_dir):
    """The original guarantee, kept with a new mechanism: a process that is
    GENUINELY unresponsive (answers nothing, not even the liveness probe) is
    torn down on timeout and a fresh one is spawned on the next call. The
    fake's "hang_hard" freezes the whole process: no reply to the request,
    no reply to the follow-up liveness probe.
    """
    leaf_dir, script = fake_leaf_dir
    client = LeafClient(leaf_dir, command=[sys.executable, str(script)],
                        probe_timeout=0.5)
    client.start()
    old_pid = client._proc.pid

    with pytest.raises(LeafTimeoutError):
        client.call("hang_hard", {}, timeout=1)

    # After the probe also went unanswered, the client must have torn down
    # the stuck process rather than leaving it running for reuse.
    assert client._proc is None

    result = client.call("echo", {"z": 3}, timeout=5)
    assert result == {"echo": {"z": 3}}
    new_pid = client._proc.pid
    assert new_pid != old_pid, "expected a freshly spawned process after a timeout"
    client.stop()


def test_timeout_on_responsive_process_leaves_it_alive(fake_leaf_dir):
    """Review issue 4: with the concurrent transport, "timeout" no longer
    implies "hung" -- a reflex get_world_state arriving 0.1s late because
    Node was mid-pathfind or in GC must NOT kill the leaf and disconnect
    the bot mid-goal. The fake's "slow" process still answers the liveness
    probe immediately, proving it is healthy; the call still times out for
    its caller, but the process survives and is reused.
    """
    leaf_dir, script = fake_leaf_dir
    client = LeafClient(leaf_dir, command=[sys.executable, str(script)])
    client.start()
    old_pid = client._proc.pid

    with pytest.raises(LeafTimeoutError):
        client.call("slow", {"s": 3}, timeout=1)

    assert client._proc is not None, "healthy process was killed for one late reply"
    assert client._proc.pid == old_pid
    assert client._proc.poll() is None
    assert client.call("echo", {"k": 1}, timeout=5) == {"echo": {"k": 1}}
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
    while a multi-second call() from another thread (an actuator's move_to)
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

def test_concurrent_stop_fails_the_in_flight_call_immediately(fake_leaf_dir):
    """Review issue 4 (EOF half): teardown must push a sentinel into every
    pending queue, so an in-flight waiter fails IMMEDIATELY with a clear
    LeafError instead of sitting out its own full timeout (previously the
    reader thread exited silently on EOF and this waiter burned its whole
    2s -- with the real 60s action timeout, a whole minute). Also still
    covers the original regression: never an AttributeError from the
    cleanup path.
    """
    leaf_dir, script = fake_leaf_dir
    client = LeafClient(leaf_dir, command=[sys.executable, str(script)])
    client.start()

    raised: list = []
    failed_at: list = []

    def slow_worker() -> None:
        try:
            client.call("slow", {"s": 30}, timeout=20)
        except Exception as exc:
            raised.append(exc)
            failed_at.append(time.monotonic())

    t = threading.Thread(target=slow_worker)
    t.start()
    time.sleep(0.5)  # slow call is in flight and waiting on its slot
    stopped_at = time.monotonic()
    client.stop()    # concurrent teardown: self._proc becomes None
    t.join(timeout=10)

    assert len(raised) == 1
    assert isinstance(raised[0], LeafError), (
        f"expected LeafError, got {type(raised[0]).__name__}: {raised[0]}"
    )
    assert "exited" in str(raised[0]) or "stopped" in str(raised[0])
    # "Immediately": nowhere near the call's own 20s timeout.
    assert failed_at[0] - stopped_at < 5.0


def test_crash_fails_every_pending_waiter_immediately(fake_leaf_dir):
    """Several calls in flight when the process dies: ALL of them must fail
    promptly via the EOF sentinel, not serially wait out their own timeouts."""
    leaf_dir, script = fake_leaf_dir
    client = LeafClient(leaf_dir, command=[sys.executable, str(script)])
    client.start()

    errors: list = []
    barrier = threading.Barrier(3)

    def waiter() -> None:
        barrier.wait()
        try:
            client.call("slow", {"s": 30}, timeout=20)
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=waiter) for _ in range(2)]
    for t in threads:
        t.start()
    barrier.wait()
    time.sleep(0.5)  # both slow calls in flight
    started = time.monotonic()
    with pytest.raises(LeafError):
        client.call("boom", {}, timeout=10)
    for t in threads:
        t.join(timeout=10)
    elapsed = time.monotonic() - started

    assert len(errors) == 2
    assert all(isinstance(e, LeafError) for e in errors), errors
    assert elapsed < 5.0, f"pending waiters took {elapsed:.1f}s to fail after the crash"


def test_nonfinite_params_raise_leaf_error_without_touching_the_process(fake_leaf_dir):
    """Review issue 3 (wire half): json.dumps would emit literal NaN, which
    Node's JSON.parse rejects -- the line would be dropped and the call
    would hang for its full timeout, after which the old timeout path
    killed the leaf. allow_nan=False turns it into an immediate, clear
    LeafError, and the healthy process is left completely alone.
    """
    leaf_dir, script = fake_leaf_dir
    client = LeafClient(leaf_dir, command=[sys.executable, str(script)])
    client.start()
    pid = client._proc.pid

    for bad in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(LeafError):
            client.call("move_to", {"x": bad, "y": 64, "z": 10}, timeout=5)

    assert client._pending == {}, "unserializable call leaked a pending slot"
    assert client._proc is not None and client._proc.pid == pid
    assert client.call("echo", {"x": 1}, timeout=5) == {"echo": {"x": 1}}
    client.stop()


def test_respawn_storm_is_bounded_by_backoff(tmp_path):
    """Review issue 5 (spec section 6: auto-reconnect WITH backoff). When the
    Minecraft server is down, the real Node leaf exits immediately on the
    failed connection -- and the unstoppable 10 Hz reflex loop plus status
    polls used to respawn it on every single call, ~10+ processes/second
    forever. With backoff, a hammering caller gets fast, clear
    "leaf down, retrying in Ns" errors and the actual spawn count stays
    bounded and growing-interval-spaced.
    """
    script = tmp_path / "dies.py"
    marker = tmp_path / "spawns.log"
    script.write_text(
        "import sys, os" + chr(10)
        + f"open({str(marker)!r}, 'a').write(str(os.getpid()) + chr(10))" + chr(10)
        + "sys.exit(1)" + chr(10)
    )
    client = LeafClient(tmp_path, command=[sys.executable, str(script)],
                        backoff_base=0.2, backoff_max=1.0)

    errors: list = []
    deadline = time.monotonic() + 1.5
    attempts = 0
    while time.monotonic() < deadline:
        attempts += 1
        try:
            client.call("echo", {}, timeout=1)
        except LeafError as exc:
            errors.append(str(exc))
        except LeafTimeoutError as exc:
            errors.append(str(exc))
        time.sleep(0.005)  # ~200 calls/s: a harsher hammer than the 10 Hz reflex

    spawns = marker.read_text().strip().splitlines() if marker.exists() else []
    assert attempts > 50, "test harness too slow to prove anything"
    # Without backoff this would be ~one spawn per attempt (hundreds).
    assert len(spawns) <= 8, (
        f"{len(spawns)} spawns in 1.5s across {attempts} attempts -- backoff absent"
    )
    assert any("retrying in" in e for e in errors), (
        "expected clear 'leaf down, retrying in Ns' errors during the backoff window"
    )
    client.stop()


def test_backoff_resets_after_a_successful_call(fake_leaf_dir):
    leaf_dir, script = fake_leaf_dir
    client = LeafClient(leaf_dir, command=[sys.executable, str(script)],
                        backoff_base=0.2, backoff_max=1.0)
    client.start()

    # Two crashes in a row: the second one lands us inside a backoff window.
    with pytest.raises(LeafError):
        client.call("boom", {}, timeout=5)
    with pytest.raises(LeafError):
        client.call("boom", {}, timeout=5)

    # Wait the window out; the next call succeeds and must clear the state...
    time.sleep(0.3)
    assert client.call("echo", {"a": 1}, timeout=5) == {"echo": {"a": 1}}
    assert client._spawn_failures == 0

    # ...so a single later crash respawns immediately again (first failure is
    # always retried without delay -- a lone hiccup costs nothing).
    with pytest.raises(LeafError):
        client.call("boom", {}, timeout=5)
    assert client.call("echo", {"b": 2}, timeout=5) == {"echo": {"b": 2}}
    client.stop()


def test_close_latches_shutdown_and_refuses_respawn(fake_leaf_dir_marker):
    """Review issue 8: main()'s finally used to race the unstoppable reflex
    thread, whose next tick respawned Node before process exit -- leaving a
    ghost player logged into the server. close() stops the process AND
    latches, so any late call from the reflex thread gets a clear error
    instead of a fresh Node process.
    """
    leaf_dir, script, marker = fake_leaf_dir_marker
    client = LeafClient(leaf_dir, command=[sys.executable, str(script), str(marker)])
    client.start()
    assert client.call("echo", {"a": 1}, timeout=5) == {"echo": {"a": 1}}

    client.close()

    assert client._proc is None
    with pytest.raises(LeafError, match="clos"):
        client.call("get_world_state", {}, timeout=5)
    # No new process was spawned by the refused call.
    assert len(marker.read_text().strip().splitlines()) == 1

def test_timeout_does_not_kill_a_process_respawned_by_another_thread(fake_leaf_dir_marker):
    """The failing call's cleanup must only ever touch the process it
    actually wrote to. If another thread already tore it down and respawned
    a fresh one, the cleanup must leave that fresh process alone. (The
    in-flight call now fails fast with LeafError via the exit sentinel when
    its process is stopped, rather than waiting out its timeout.)
    """
    leaf_dir, script, marker = fake_leaf_dir_marker
    client = LeafClient(leaf_dir, command=[sys.executable, str(script), str(marker)])
    client.start()

    def slow_worker() -> None:
        with pytest.raises((LeafError, LeafTimeoutError)):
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

def test_crash_detected_by_the_timeout_path_still_counts_toward_backoff(tmp_path):
    """White-box regression: _handle_call_timeout's crashed branch nulls
    self._gen, which makes the reader thread's EOF cleanup (guarded by
    `self._gen is gen`) skip _record_process_failure_locked() -- so a crash
    detected via a timed-out call was forgiven one backoff rung. The branch
    must count the failure itself."""
    class DeadGen:
        def poll_dead(self):
            return True

        def teardown(self):
            pass

    client = LeafClient(tmp_path, command=[sys.executable, "-c", "pass"])
    gen = DeadGen()
    client._gen = gen

    with pytest.raises(LeafError, match="exited"):
        client._handle_call_timeout("move_to", 1.0, call_id=1, gen=gen)

    assert client._gen is None
    assert client._spawn_failures == 1, (
        "a crash observed by the timeout path was not counted toward backoff"
    )
