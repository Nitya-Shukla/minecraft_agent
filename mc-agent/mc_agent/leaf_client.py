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
    def __init__(self, leaf_dir: Path, command: list[str] | None = None):
        self._leaf_dir = leaf_dir
        self._command = command or ["node", "index.mjs"]
        self._proc: subprocess.Popen | None = None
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
        self._pending = {}
        self._reader_thread = threading.Thread(target=self._read_loop, daemon=True)
        self._reader_thread.start()

    def _read_loop(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        for line in self._proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            q = self._pending.get(msg.get("id"))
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

            assert self._proc is not None and self._proc.stdin is not None
            try:
                self._proc.stdin.write(json.dumps({"id": call_id, "method": method, "params": params}) + "\n")
                self._proc.stdin.flush()
            except (BrokenPipeError, OSError) as exc:
                self._pending.pop(call_id, None)
                self.stop()
                raise LeafError(f"failed to send '{method}': {exc}") from exc

        try:
            msg = q.get(timeout=timeout)
        except queue.Empty:
            self._pending.pop(call_id, None)
            crashed = self._proc.poll() is not None
            self.stop()
            if crashed:
                raise LeafError(f"mc-leaf process exited while waiting for '{method}'")
            raise LeafTimeoutError(f"'{method}' timed out after {timeout}s")

        self._pending.pop(call_id, None)
        if "error" in msg:
            raise LeafError(msg["error"])
        return msg["result"]

    def stop(self) -> None:
        if self._proc is not None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._proc.kill()
            self._proc = None
