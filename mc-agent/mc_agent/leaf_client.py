import json
import queue
import subprocess
import threading
from pathlib import Path
from typing import Any


class LeafTimeoutError(Exception):
    pass


class LeafError(Exception):
    pass


class LeafClient:
    """Client for the mc-leaf stdio JSON-RPC executor.

    Concurrency model: call() may be invoked from multiple threads at once
    (the Director's multi-second move_to and a Reflex tick's abort/state
    read). A single reader thread demultiplexes response lines by ``id`` into
    per-request slots, so a slow call never delays a fast one -- this is the
    transport property that makes Reflex preemption (spec section 4)
    physically possible. ``self._lock`` covers only the liveness-check ->
    respawn -> write critical section (the TOCTOU fix), never the wait for a
    response.
    """

    def __init__(self, leaf_dir: Path, command: list[str] | None = None):
        self._leaf_dir = leaf_dir
        self._command = command or ["node", "index.mjs"]
        self._proc: subprocess.Popen | None = None
        # Never reset across respawns, so an id can never collide with one
        # from an earlier process generation -- a late line read by a lingering
        # old reader thread can therefore never be routed into a new request's
        # slot.
        self._next_id = 1
        self._pending: dict[int, queue.Queue] = {}
        self._reader_thread: threading.Thread | None = None
        self._lock = threading.Lock()

    def start(self) -> None:
        with self._lock:
            self._start_locked()

    def _start_locked(self) -> None:
        self._proc = subprocess.Popen(
            self._command,
            cwd=self._leaf_dir,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        # Fresh pending table per process generation; the reader thread binds
        # to THIS process's stdout and THIS table, so a reader from a previous
        # generation can never touch the new one.
        pending: dict[int, queue.Queue] = {}
        self._pending = pending
        self._reader_thread = threading.Thread(
            target=self._read_loop, args=(self._proc, pending), daemon=True
        )
        self._reader_thread.start()

    def _read_loop(self, proc: subprocess.Popen, pending: dict[int, queue.Queue]) -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            # A response whose id has no slot (it timed out and was cleaned
            # up, or was never ours) is discarded here: pending.get() misses
            # and the line is dropped without touching any other request.
            q = pending.get(msg.get("id"))
            if q is not None:
                q.put(msg)

    def call(self, method: str, params: dict, timeout: float = 10.0) -> Any:
        with self._lock:
            if self._proc is None or self._proc.poll() is not None:
                self._start_locked()

            call_id = self._next_id
            self._next_id += 1
            q: queue.Queue = queue.Queue()
            self._pending[call_id] = q
            proc = self._proc

            assert proc is not None and proc.stdin is not None
            try:
                proc.stdin.write(json.dumps({"id": call_id, "method": method, "params": params}) + "\n")
                proc.stdin.flush()
            except (BrokenPipeError, OSError) as exc:
                self._pending.pop(call_id, None)
                # Already holding the lock: use the unlocked teardown.
                self._stop_locked()
                raise LeafError(f"failed to send '{method}': {exc}") from exc

        # Wait OUTSIDE the lock, on this request's own slot: concurrent
        # call()s from other threads proceed independently and responses may
        # arrive in any order.
        try:
            msg = q.get(timeout=timeout)
        except queue.Empty:
            with self._lock:
                self._pending.pop(call_id, None)
                # ``proc`` is the process this request was written to. While
                # we waited, another thread may have stop()ped it (self._proc
                # is now None) or respawned a fresh one (self._proc is a
                # different object). Only report a crash -- and only tear
                # down -- if OUR process is still the current one; a process
                # some other thread already replaced or removed is not ours
                # to kill, and this call simply timed out.
                if self._proc is proc:
                    crashed = proc.poll() is not None
                    self._stop_locked()
                else:
                    crashed = False
            if crashed:
                raise LeafError(f"mc-leaf process exited while waiting for '{method}'")
            raise LeafTimeoutError(f"'{method}' timed out after {timeout}s")

        with self._lock:
            self._pending.pop(call_id, None)
        if "error" in msg:
            raise LeafError(msg["error"])
        return msg["result"]

    def stop(self) -> None:
        with self._lock:
            self._stop_locked()

    def _stop_locked(self) -> None:
        proc = self._proc
        if proc is None:
            return
        # Clear the reference before tearing down, so no concurrent caller
        # can observe (and write to) a half-torn-down process.
        self._proc = None
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
