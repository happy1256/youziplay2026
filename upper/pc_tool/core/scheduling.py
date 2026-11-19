"""Best-effort Linux thread priorities without realtime scheduling."""
from __future__ import annotations

import os
import json
import threading
from pathlib import Path


def set_current_thread_nice(value: int) -> bool:
    """Lower one native thread's CPU priority; never changes scheduling policy."""
    if not hasattr(os, "setpriority") or not hasattr(threading, "get_native_id"):
        return False
    try:
        os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), int(value))
        return True
    except (AttributeError, OSError, PermissionError):
        return False


class LatestJsonMirror:
    """Write low-rate observability off critical/UI threads, latest value only."""

    def __init__(self, path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._pending = None
        self.error = ""
        self._thread = threading.Thread(target=self._run, name="performance-mirror", daemon=True)
        self._thread.start()

    def publish(self, value: dict) -> None:
        with self._lock:
            self._pending = dict(value)
        self._wake.set()

    def _run(self) -> None:
        set_current_thread_nice(8)
        while not self._stop.is_set():
            if not self._wake.wait(0.5):
                continue
            self._wake.clear()
            with self._lock:
                value = self._pending
                self._pending = None
            if value is None:
                continue
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                temp = self.path.with_name(self.path.name + ".tmp")
                temp.write_text(json.dumps(value, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
                os.replace(temp, self.path)
                self.error = ""
            except OSError as exc:
                self.error = type(exc).__name__
            # Coalesce bursts even if a caller publishes more often later.
            self._stop.wait(0.2)

    def close(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread.is_alive():
            self._thread.join(timeout=0.5)
