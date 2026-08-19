import json
import queue
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from mc_agent import config


class LeafTimeoutError(Exception):
    pass


class LeafError(Exception):
    pass


# Sentinel pushed into every pending queue when a process generation dies
# (EOF on its stdout) or is deliberately stopped: waiters must fail
# immediately with a clear error, never sit out their own full timeout
# against a process that no longer exists.
_PROC_EXIT = object()


class LeafClient:
    """Client for the mc-leaf stdio JSON-RPC executor.

    Concurrency model: call() may be invoked from multiple threads at once
    (an actuator tool's multi-second move_to and a Reflex tick's abort/state
    read). A single reader thread demultiplexes response lines by ``id`` into
    per-request slots, so a slow call never delays a fast one -- this is the
    transport property that makes Reflex preemption (spec section 4)
    physically possible. ``self._lock`` covers only the liveness-check ->
    respawn -> write critical section (the TOCTOU fix), never the wait for a
    response.

    Failure semantics (spec section 6):

    * A call that times out while the process is still alive probes it with
      an ``abort`` request first: any reply proves the Node event loop is
      alive (it was merely late -- mid-pathfind, GC pause), and the process
      is left running. Only a process that also ignores the probe is
      genuinely stuck and gets torn down.
    * When a process generation dies (crash, disconnect-exit, deliberate
      stop), every in-flight waiter of that generation fails immediately via
      the ``_PROC_EXIT`` sentinel.
    * Respawn-on-call is throttled by an exponential backoff ("auto-reconnect
      with backoff"): the first failure is retried immediately (a lone hiccup
      costs nothing), repeated consecutive failures grow the cooldown up to
      ``backoff_max``; inside the window call() raises a clear
      "leaf down, retrying in Ns" LeafError instead of spawning yet another
      doomed Node process (the unstoppable 10 Hz reflex loop would otherwise
      spawn ~10 processes per second for as long as the server is down).
    * close() latches shutdown: the process is stopped AND any later call
      (e.g. from the unstoppable reflex thread racing process exit) is
      refused instead of respawning a ghost bot.
    """

    def __init__(self, leaf_dir: Path, command: list[str] | None = None,
                 backoff_base: float | None = None,
                 backoff_max: float | None = None,
                 probe_timeout: float | None = None):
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
        self._closed = False
        self._spawn_failures = 0
        self._backoff_until = 0.0
        self._backoff_base = (backoff_base if backoff_base is not None
                              else config.LEAF_BACKOFF_BASE)
        self._backoff_max = (backoff_max if backoff_max is not None
                             else config.LEAF_BACKOFF_MAX)
        self._probe_timeout = (probe_timeout if probe_timeout is not None
                               else config.LEAF_ABORT_PROBE_TIMEOUT)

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
        # EOF: this process generation is gone (crashed, exited on
        # disconnect, or was stopped). Fail every waiter of THIS generation
        # immediately -- without the sentinel, each in-flight call would sit
        # out its own full timeout against a corpse. If the death was
        # unexpected (self._proc still points at this process), record it
        # toward the reconnect backoff; a deliberate stop() already cleared
        # self._proc and counts for nothing.
        with self._lock:
            if self._proc is proc:
                self._proc = None
                self._record_process_failure_locked()
            for q in pending.values():
                q.put(_PROC_EXIT)

    def _record_process_failure_locked(self) -> None:
        """Grow the respawn backoff window. The first consecutive failure is
        free (immediate retry); from the second on the window doubles up to
        ``backoff_max``."""
        self._spawn_failures += 1
        if self._spawn_failures >= 2:
            delay = min(self._backoff_base * (2 ** (self._spawn_failures - 2)),
                        self._backoff_max)
            self._backoff_until = time.monotonic() + delay

    def call(self, method: str, params: dict, timeout: float = 10.0) -> Any:
        with self._lock:
            if self._closed:
                raise LeafError(
                    f"leaf client is closed (agent shutting down); refusing to "
                    f"respawn mc-leaf for '{method}'"
                )
            if self._proc is None or self._proc.poll() is not None:
                now = time.monotonic()
                if now < self._backoff_until:
                    remaining = self._backoff_until - now
                    raise LeafError(
                        f"leaf down, retrying in {remaining:.1f}s "
                        f"(after {self._spawn_failures} consecutive failures)"
                    )
                self._start_locked()

            call_id = self._next_id
            self._next_id += 1
            q: queue.Queue = queue.Queue()
            self._pending[call_id] = q
            proc = self._proc

            assert proc is not None and proc.stdin is not None
            try:
                # allow_nan=False: Python's json would happily emit literal
                # NaN/Infinity, which Node's JSON.parse REJECTS -- the leaf
                # would silently drop the line and never respond, wedging this
                # call for its full timeout. Nothing unserializable may ever
                # reach the wire silently.
                payload = json.dumps(
                    {"id": call_id, "method": method, "params": params},
                    allow_nan=False,
                )
            except (TypeError, ValueError) as exc:
                self._pending.pop(call_id, None)
                raise LeafError(
                    f"params for '{method}' are not JSON-serializable "
                    f"(non-finite number?): {exc}"
                ) from exc
            try:
                proc.stdin.write(payload + "\n")
                proc.stdin.flush()
            except (BrokenPipeError, OSError) as exc:
                self._pending.pop(call_id, None)
                # The pipe broke: this process generation is dead. Count it
                # toward the backoff and tear down (already holding the lock).
                self._record_process_failure_locked()
                self._stop_locked()
                raise LeafError(f"failed to send '{method}': {exc}") from exc

        # Wait OUTSIDE the lock, on this request's own slot: concurrent
        # call()s from other threads proceed independently and responses may
        # arrive in any order.
        try:
            msg = q.get(timeout=timeout)
        except queue.Empty:
            return self._handle_call_timeout(method, timeout, call_id, proc)

        with self._lock:
            self._pending.pop(call_id, None)
            if msg is not _PROC_EXIT:
                # A real response proves the transport round-trip works:
                # clear the reconnect backoff.
                self._spawn_failures = 0
                self._backoff_until = 0.0
        if msg is _PROC_EXIT:
            raise LeafError(
                f"mc-leaf process exited (or was stopped) while waiting for '{method}'"
            )
        if "error" in msg:
            raise LeafError(msg["error"])
        return msg["result"]

    def _handle_call_timeout(self, method: str, timeout: float, call_id: int,
                             proc: subprocess.Popen):
        """The request's own timeout elapsed with no response and no exit
        sentinel. With the concurrent transport, that no longer implies the
        process is hung -- it may simply be late (mid-pathfind, GC pause).
        Probe before killing: only a process that also ignores an ``abort``
        is genuinely stuck.
        """
        with self._lock:
            self._pending.pop(call_id, None)
            # ``proc`` is the process this request was written to. While we
            # waited, another thread may have stop()ped it or respawned a
            # fresh one; a process some other thread already replaced or
            # removed is not ours to probe or kill.
            current = self._proc is proc
            crashed = current and proc.poll() is not None
            if crashed:
                # Died without the reader's EOF cleanup having run yet; the
                # reader will still deliver sentinels and count the failure.
                self._proc = None
        if crashed:
            raise LeafError(f"mc-leaf process exited while waiting for '{method}'")
        if not current:
            raise LeafTimeoutError(f"'{method}' timed out after {timeout}s")

        if self._probe_abort(proc):
            # Alive and answering: it was merely late. The caller's request
            # failed (and the probe's abort cancelled whatever the leaf was
            # grinding on), but a healthy process is never killed for one
            # late reply -- that used to disconnect the bot mid-goal.
            raise LeafTimeoutError(
                f"'{method}' timed out after {timeout}s "
                "(leaf still responsive; process left running)"
            )

        # Genuinely unresponsive: the original guarantee -- a timeout tears
        # down a truly stuck process so the next call gets a fresh one.
        with self._lock:
            if self._proc is proc:
                self._stop_locked()
        raise LeafTimeoutError(
            f"'{method}' timed out after {timeout}s and the leaf ignored an "
            f"abort probe for {self._probe_timeout}s; process killed"
        )

    def _probe_abort(self, proc: subprocess.Popen) -> bool:
        """Send an ``abort`` to a suspect process. Any reply -- result or
        error envelope, e.g. 'bot_not_spawned' -- proves the Node event loop
        is alive. Returns True when the process answered (or is no longer
        ours to judge), False when it stayed silent or the pipe is broken."""
        probe_q: queue.Queue = queue.Queue()
        with self._lock:
            if self._proc is not proc:
                return True  # replaced/stopped by another thread: not ours to kill
            probe_id = self._next_id
            self._next_id += 1
            self._pending[probe_id] = probe_q
            try:
                assert proc.stdin is not None
                proc.stdin.write(
                    json.dumps({"id": probe_id, "method": "abort", "params": {}}) + "\n")
                proc.stdin.flush()
            except (BrokenPipeError, OSError):
                self._pending.pop(probe_id, None)
                return False
        try:
            msg = probe_q.get(timeout=self._probe_timeout)
        except queue.Empty:
            msg = None
        with self._lock:
            self._pending.pop(probe_id, None)
        return msg is not None and msg is not _PROC_EXIT

    def stop(self) -> None:
        with self._lock:
            self._stop_locked()

    def close(self) -> None:
        """Stop the process AND latch shutdown: every later call() is refused
        with a clear error instead of respawning. This is what process exit
        must use -- the unstoppable reflex thread's next tick would otherwise
        race a plain stop() and respawn Node just before exit, leaving a
        ghost player logged into the server."""
        with self._lock:
            self._closed = True
            self._stop_locked()

    def _stop_locked(self) -> None:
        proc = self._proc
        if proc is None:
            return
        # Clear the reference before tearing down, so no concurrent caller
        # can observe (and write to) a half-torn-down process. The reader
        # thread sees EOF after terminate() and delivers the exit sentinel to
        # every pending waiter of this generation.
        self._proc = None
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
