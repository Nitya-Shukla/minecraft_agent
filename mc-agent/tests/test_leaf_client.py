import sys
import textwrap
import threading
from pathlib import Path

import pytest

from mc_agent.leaf_client import LeafClient, LeafTimeoutError, LeafError

FAKE_LEAF = textwrap.dedent("""
    import sys, json, os
    marker_path = sys.argv[1] if len(sys.argv) > 1 else None
    if marker_path:
        with open(marker_path, "a") as f:
            f.write(str(os.getpid()) + "\\n")
    for line in sys.stdin:
        msg = json.loads(line)
        if msg["method"] == "slow":
            import time; time.sleep(5)
        if msg["method"] == "boom":
            raise SystemExit(1)
        print(json.dumps({"id": msg["id"], "result": {"echo": msg["params"]}}), flush=True)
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
