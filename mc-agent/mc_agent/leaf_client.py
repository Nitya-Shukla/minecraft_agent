import json
import os
import queue
import signal
import socket as socket_mod
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable

from mc_agent import config


class LeafTimeoutError(Exception):
    pass


class LeafError(Exception):
    pass


# Sentinel pushed into every pending queue when a transport generation dies
# (EOF on its stream) or is deliberately stopped: waiters must fail
# immediately with a clear error, never sit out their own full timeout
# against a transport that no longer exists.
_PROC_EXIT = object()


class _StdioGen:
    """One spawned stdio subprocess generation (private-process mode).

    Teardown terminates the process: in this mode the Node process is OURS
    -- nobody else shares the bot, so a dead client must take its private
    bot connection down with it.
    """

    def __init__(self, proc: subprocess.Popen):
        self.proc = proc

    def write_line(self, line: str) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(line + "\n")
        self.proc.stdin.flush()

    def lines(self):
        assert self.proc.stdout is not None
        yield from self.proc.stdout

    def poll_dead(self) -> bool:
        return self.proc.poll() is not None

    def teardown(self) -> None:
        proc = self.proc
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()

    def kill_stuck(self) -> None:
        self.teardown()


class _SocketGen:
    """One Unix-socket connection generation (shared-daemon mode).

    Teardown DISCONNECTS ONLY: the daemon is shared with other clients (the
    Hermes chat plugin) and the bot deliberately outlives any one client.
    The single exception is ``kill_stuck()``: a daemon that ignored even a
    liveness probe is wedged for EVERY client, and its listening socket
    would keep accepting doomed connections forever -- so it is killed,
    letting the next call spawn a healthy replacement. Two paths find its
    pid: the Popen handle when THIS generation spawned the daemon, and
    otherwise ``<socket_path>.pid`` -- the daemon writes its pid there on
    successful bind and removes it on clean exit (the pinned mc-leaf
    contract), which covers daemons started by another client, by
    scripts/mc-stack.sh, or whose handle was lost across a reconnect. A
    HEALTHY daemon is never killed through either path: kill_stuck() runs
    only after the probe went unanswered.
    """

    def __init__(self, sock: socket_mod.socket,
                 spawned_daemon: subprocess.Popen | None = None,
                 socket_path: Path | None = None):
        self.sock = sock
        self._file = sock.makefile("r", encoding="utf-8")
        self.spawned_daemon = spawned_daemon
        self._socket_path = socket_path
        self._dead = False

    def write_line(self, line: str) -> None:
        self.sock.sendall((line + "\n").encode("utf-8"))

    def lines(self):
        yield from self._file

    def poll_dead(self) -> bool:
        return self._dead

    def teardown(self) -> None:
        self._dead = True
        try:
            self.sock.shutdown(socket_mod.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass
        # Reap a spawned daemon that already exited on its own (never kill a
        # live one here -- the bot outlives clients by design).
        if self.spawned_daemon is not None:
            self.spawned_daemon.poll()

    def kill_stuck(self) -> None:
        self.teardown()
        daemon = self.spawned_daemon
        if daemon is not None and daemon.poll() is None:
            daemon.kill()
            try:
                daemon.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        # Also (or instead, when there is no handle): the pidfile path. After
        # a handle-kill this just cleans up the stale pidfile; without a
        # handle it is the only way to stop a wedged daemon from accepting
        # doomed connections from every client forever.
        self._kill_via_pidfile()

    def _kill_via_pidfile(self) -> None:
        """Kill the daemon named by ``<socket_path>.pid`` and remove the
        file. Only ever called after a failed liveness probe (the daemon is
        provably wedged for every client). A missing, unparsable, or
        stale pidfile degrades to doing nothing -- never guess at a pid."""
        path = self._socket_path
        if path is None:
            return
        pidfile = Path(str(path) + ".pid")
        try:
            raw = pidfile.read_text().strip()
        except OSError:
            return  # no pidfile: nothing identifiable to kill
        try:
            pid = int(raw)
        except ValueError:
            return  # garbage: not ours to guess about
        if pid <= 1 or pid == os.getpid():
            return
        try:
            # SIGKILL, not SIGTERM: a daemon that ignored the probe has a
            # wedged event loop and will not run signal handlers either.
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass  # stale pidfile: the process is already gone
        except (PermissionError, OSError):
            return  # not our process to kill; leave its pidfile alone too
        else:
            # Wait briefly for the pid to actually die, so the next call's
            # respawn isn't racing a corpse that still holds the socket (and
            # the daemon's bind lock).
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.05)
        # SIGKILL denies the daemon its own clean-exit pidfile removal; do it
        # for it -- but only if the file still names the pid we just dealt
        # with (never clobber a fresh daemon's file).
        try:
            if pidfile.read_text().strip() == raw:
                pidfile.unlink()
        except OSError:
            pass


class LeafClient:
    """Client for the mc-leaf JSON-RPC executor, over one of two transports:

    * **Unix socket (shared-daemon mode)** -- ``socket_path`` given. The leaf
      is a long-lived daemon many clients share (this MCP server acting, the
      Hermes chat plugin talking -- ONE bot does both). start()/call()
      connect to the socket; if nothing is listening the daemon is spawned
      detached and the connect is retried with a bounded timeout. Two
      processes racing to spawn is fine: the daemon refuses to bind over a
      live socket, the loser exits, and both clients connect to the winner.
      close()/stop() disconnect WITHOUT killing the daemon.
    * **stdio (private-process mode)** -- no ``socket_path``. The original
      transport: spawn ``command`` as a child and speak newline JSON on its
      pipes; teardown terminates it. Kept because it needs no daemon or
      socket (useful for one-off runs) and because the transport-independent
      machinery below is most directly exercised by its fake-subprocess
      suite.

    Concurrency model (both transports): call() may be invoked from multiple
    threads at once (an actuator tool's multi-second move_to and a Reflex
    tick's abort/state read). A single reader thread demultiplexes response
    lines by ``id`` into per-request slots, so a slow call never delays a
    fast one -- this is the transport property that makes Reflex preemption
    (spec section 4) physically possible. Server pushes -- lines with an
    ``event`` key and no ``id`` (``ready``, ``chat``) -- are routed to the
    ``on_event`` callback, never into the pending-response table.
    ``self._lock`` covers only the liveness-check -> reconnect -> write
    critical section (the TOCTOU fix), never the wait for a response.

    Failure semantics (spec section 6):

    * A call that times out while the transport is still up probes it with
      a no-op ``ping`` request first: any reply -- including the leaf's
      unknown-method error envelope, since the leaf has no ping method --
      proves the Node event loop is alive (it was merely late --
      mid-pathfind, GC pause), and the leaf is left running. The probe is
      deliberately side-effect-free: it used to be an ``abort``, which on a
      SHARED daemon cancels an in-flight actuator some other client issued.
      Only a leaf that also ignores the probe is genuinely stuck and gets
      torn down (stdio: the process is killed; socket: this client
      disconnects and kills the wedged daemon -- via its Popen handle when
      this client spawned it, else via the ``<socket_path>.pid`` file the
      daemon writes on bind).
    * When a transport generation dies (crash, disconnect-exit, deliberate
      stop), every in-flight waiter of that generation fails immediately via
      the ``_PROC_EXIT`` sentinel.
    * Reconnect-on-call is throttled by an exponential backoff ("auto-
      reconnect with backoff"): the first failure is retried immediately (a
      lone hiccup costs nothing), repeated consecutive failures grow the
      cooldown up to ``backoff_max``; inside the window call() raises a
      clear "leaf down, retrying in Ns" LeafError instead of spawning yet
      another doomed daemon/process (the unstoppable 10 Hz reflex loop would
      otherwise spawn ~10 per second for as long as the Minecraft server is
      down -- the daemon exits non-zero when its bot disconnects, so clients
      own restart *and* its throttling).
    * close() latches shutdown: this client's transport is torn down AND any
      later call (e.g. from the unstoppable reflex thread racing process
      exit) is refused instead of reconnecting. In stdio mode that still
      prevents the old ghost-bot bug (a private Node process respawned just
      before exit). In socket mode the bot SURVIVING us is the design -- the
      latch merely stops the reflex thread from re-dialing (or re-spawning a
      daemon) while the interpreter is going down.
    """

    def __init__(self, leaf_dir: Path, command: list[str] | None = None,
                 backoff_base: float | None = None,
                 backoff_max: float | None = None,
                 probe_timeout: float | None = None,
                 socket_path: Path | str | None = None,
                 connect_timeout: float | None = None,
                 on_event: Callable[[dict], None] | None = None):
        self._leaf_dir = leaf_dir
        self._command = command or ["node", "index.mjs"]
        self._socket_path = Path(socket_path) if socket_path is not None else None
        self._connect_timeout = (connect_timeout if connect_timeout is not None
                                 else config.LEAF_CONNECT_TIMEOUT)
        self._on_event = on_event
        self._gen: _StdioGen | _SocketGen | None = None
        # Never reset across reconnects, so an id can never collide with one
        # from an earlier generation -- a late line read by a lingering old
        # reader thread can therefore never be routed into a new request's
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

    @property
    def _proc(self) -> subprocess.Popen | None:
        """The private child process in stdio mode, None otherwise. (The
        stdio test suite's white-box assertions read this; internal code
        uses ``self._gen``.)"""
        gen = self._gen
        return gen.proc if isinstance(gen, _StdioGen) else None

    def start(self) -> None:
        with self._lock:
            self._start_locked()

    def _start_locked(self) -> None:
        if self._socket_path is not None:
            gen: _StdioGen | _SocketGen = self._connect_socket_locked()
        else:
            gen = _StdioGen(subprocess.Popen(
                self._command,
                cwd=self._leaf_dir,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                text=True,
                bufsize=1,
            ))
        self._gen = gen
        # Fresh pending table per generation; the reader thread binds to
        # THIS generation's stream and THIS table, so a reader from a
        # previous generation can never touch the new one.
        pending: dict[int, queue.Queue] = {}
        self._pending = pending
        self._reader_thread = threading.Thread(
            target=self._read_loop, args=(gen, pending), daemon=True
        )
        self._reader_thread.start()

    # ── Shared-daemon connection ─────────────────────────────────────────

    def _connect_socket_locked(self) -> _SocketGen:
        """Connect to the daemon's Unix socket, spawning the daemon if
        nothing is listening. Bounded: gives up with LeafError (counted
        toward the reconnect backoff) after ``connect_timeout``.

        Handles both awkward states without deadlocking:

        * socket file absent, or present but stale (nothing listening --
          connect() fails either way): spawn the daemon, which removes any
          stale file, binds, and starts accepting; keep retrying connect.
        * spawn race (another client spawned concurrently): the daemon
          refuses to bind over a live socket, so exactly one wins; "our"
          spawn losing is SUCCESS -- the retry loop connects to the winner.
        """
        path = self._socket_path
        assert path is not None
        deadline = time.monotonic() + self._connect_timeout
        spawned: subprocess.Popen | None = None
        spawn_error: Exception | None = None
        while True:
            sock = socket_mod.socket(socket_mod.AF_UNIX, socket_mod.SOCK_STREAM)
            try:
                sock.connect(str(path))
                return _SocketGen(sock, spawned_daemon=spawned, socket_path=path)
            except OSError:
                sock.close()
            if spawned is None and spawn_error is None:
                try:
                    spawned = self._spawn_daemon(path)
                except OSError as exc:
                    spawn_error = exc  # keep retrying: another client may bring one up
            if time.monotonic() >= deadline:
                self._record_process_failure_locked()
                detail = f"; spawning one failed: {spawn_error}" if spawn_error else ""
                raise LeafError(
                    f"could not connect to mc-leaf daemon at {path} within "
                    f"{self._connect_timeout:.1f}s{detail}"
                )
            time.sleep(0.05)

    def _spawn_daemon(self, path: Path) -> subprocess.Popen:
        """Launch the shared daemon detached (its own session: it must
        survive this client exiting). Its logs go to a file next to the
        socket -- nothing may share our stdio, which in stdio-MCP serving
        is the protocol wire."""
        path.parent.mkdir(parents=True, exist_ok=True)
        log_file = open(path.parent / "leaf.log", "ab")
        try:
            return subprocess.Popen(
                self._command + ["--socket", str(path)],
                cwd=self._leaf_dir,
                stdin=subprocess.DEVNULL,
                stdout=log_file,
                stderr=log_file,
                start_new_session=True,
            )
        finally:
            log_file.close()

    # ── Reader / demux ───────────────────────────────────────────────────

    def _read_loop(self, gen, pending: dict[int, queue.Queue]) -> None:
        try:
            for line in gen.lines():
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(msg, dict) and "event" in msg:
                    # Server push (no id by protocol): ready, chat. Never a
                    # response -- route to the callback, not the pending
                    # table.
                    cb = self._on_event
                    if cb is not None:
                        try:
                            cb(msg)
                        except Exception:
                            pass  # a bad handler must never kill the reader
                    continue
                # A response whose id has no slot (it timed out and was
                # cleaned up, or was never ours) is discarded here:
                # pending.get() misses and the line is dropped without
                # touching any other request.
                q = pending.get(msg.get("id"))
                if q is not None:
                    q.put(msg)
        except (OSError, ValueError):
            pass  # stream torn down underneath us == EOF
        # EOF: this generation is gone (crashed, exited on disconnect, or
        # was stopped). Fail every waiter of THIS generation immediately --
        # without the sentinel, each in-flight call would sit out its own
        # full timeout against a corpse. If the death was unexpected
        # (self._gen still points at this generation), record it toward the
        # reconnect backoff; a deliberate stop() already cleared self._gen
        # and counts for nothing.
        with self._lock:
            if self._gen is gen:
                self._gen = None
                self._record_process_failure_locked()
            for q in pending.values():
                q.put(_PROC_EXIT)

    def _record_process_failure_locked(self) -> None:
        """Grow the reconnect backoff window. The first consecutive failure
        is free (immediate retry); from the second on the window doubles up
        to ``backoff_max``."""
        self._spawn_failures += 1
        if self._spawn_failures >= 2:
            delay = min(self._backoff_base * (2 ** (self._spawn_failures - 2)),
                        self._backoff_max)
            self._backoff_until = time.monotonic() + delay

    # ── Calls ────────────────────────────────────────────────────────────

    def call(self, method: str, params: dict, timeout: float = 10.0) -> Any:
        with self._lock:
            if self._closed:
                raise LeafError(
                    f"leaf client is closed (agent shutting down); refusing to "
                    f"reconnect to mc-leaf for '{method}'"
                )
            if self._gen is None or self._gen.poll_dead():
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
            gen = self._gen

            assert gen is not None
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
                gen.write_line(payload)
            except (BrokenPipeError, OSError) as exc:
                self._pending.pop(call_id, None)
                # The pipe/socket broke: this generation is dead. Count it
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
            return self._handle_call_timeout(method, timeout, call_id, gen)

        with self._lock:
            self._pending.pop(call_id, None)
            if msg is not _PROC_EXIT:
                # A real response proves the transport round-trip works:
                # clear the reconnect backoff.
                self._spawn_failures = 0
                self._backoff_until = 0.0
        if msg is _PROC_EXIT:
            raise LeafError(
                f"mc-leaf exited (or this client was stopped) while waiting for '{method}'"
            )
        if "error" in msg:
            raise LeafError(msg["error"])
        return msg["result"]

    def _handle_call_timeout(self, method: str, timeout: float, call_id: int,
                             gen) -> Any:
        """The request's own timeout elapsed with no response and no exit
        sentinel. With the concurrent transport, that no longer implies the
        leaf is hung -- it may simply be late (mid-pathfind, GC pause).
        Probe before tearing down: only a leaf that also ignores a ``ping``
        is genuinely stuck.
        """
        with self._lock:
            self._pending.pop(call_id, None)
            # ``gen`` is the generation this request was written to. While
            # we waited, another thread may have stop()ped it or brought up
            # a fresh one; a generation some other thread already replaced
            # or removed is not ours to probe or tear down.
            current = self._gen is gen
            crashed = current and gen.poll_dead()
            if crashed:
                # Died without the reader's EOF cleanup having run yet.
                # Count the failure toward the reconnect backoff HERE:
                # clearing self._gen means the reader's own EOF cleanup
                # (guarded by `self._gen is gen`) will skip it, and nobody
                # else would. The reader still delivers exit sentinels to
                # the remaining waiters of this generation.
                self._gen = None
                self._record_process_failure_locked()
        if crashed:
            raise LeafError(f"mc-leaf exited while waiting for '{method}'")
        if not current:
            raise LeafTimeoutError(f"'{method}' timed out after {timeout}s")

        if self._probe_liveness(gen):
            # Alive and answering: it was merely late. The caller's request
            # failed but keeps grinding on the leaf (the probe is
            # deliberately a no-op -- aborting would cancel another client's
            # in-flight actuator on a shared daemon), and a healthy leaf is
            # never torn down for one late reply -- that used to disconnect
            # the bot mid-goal.
            raise LeafTimeoutError(
                f"'{method}' timed out after {timeout}s "
                "(leaf still responsive; left running)"
            )

        # Genuinely unresponsive: the original guarantee, per transport --
        # a stuck private process is killed; over the socket this client
        # disconnects and kills the wedged daemon (a wedged daemon's socket
        # would otherwise accept doomed connections from every client
        # forever). Either way the next call starts fresh.
        with self._lock:
            if self._gen is gen:
                self._gen = None
        gen.kill_stuck()
        raise LeafTimeoutError(
            f"'{method}' timed out after {timeout}s and the leaf ignored a "
            f"liveness probe for {self._probe_timeout}s; leaf torn down"
        )

    def _probe_liveness(self, gen) -> bool:
        """Send a no-op ``ping`` to a suspect leaf. Any reply -- result or
        error envelope; the real leaf has no ping method and answers
        'unknown_method' (or 'bot_not_spawned'), which is equally proof that
        the Node event loop is alive. Deliberately side-effect-free: the
        probe used to be an ``abort``, which on a shared daemon cancelled
        whatever another client was mid-way through. Returns True when it
        answered (or is no longer ours to judge), False when it stayed
        silent or the transport is broken."""
        probe_q: queue.Queue = queue.Queue()
        with self._lock:
            if self._gen is not gen:
                return True  # replaced/stopped by another thread: not ours to tear down
            probe_id = self._next_id
            self._next_id += 1
            self._pending[probe_id] = probe_q
            try:
                gen.write_line(
                    json.dumps({"id": probe_id, "method": "ping", "params": {}}))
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

    # ── Teardown ─────────────────────────────────────────────────────────

    def stop(self) -> None:
        """Tear down this client's transport. stdio: terminates the private
        Node child. Socket: disconnects only -- the shared daemon and its
        bot keep running for the other clients."""
        with self._lock:
            self._stop_locked()

    def close(self) -> None:
        """Tear down the transport AND latch shutdown: every later call() is
        refused with a clear error instead of reconnecting. Process exit
        must use this -- the unstoppable reflex thread's next tick would
        otherwise race a plain stop() and re-dial just before exit. In
        stdio mode that re-dial would spawn a fresh private Node process
        and leave a ghost player logged into the server; in socket mode the
        daemon deliberately outlives us (no ghost -- the bot staying online
        is the point), but the latch still stops the dying process from
        pointlessly reconnecting or spawning a daemon nobody asked for."""
        with self._lock:
            self._closed = True
            self._stop_locked()

    def _stop_locked(self) -> None:
        gen = self._gen
        if gen is None:
            return
        # Clear the reference before tearing down, so no concurrent caller
        # can observe (and write to) a half-torn-down transport. The reader
        # thread sees EOF after teardown and delivers the exit sentinel to
        # every pending waiter of this generation.
        self._gen = None
        gen.teardown()
