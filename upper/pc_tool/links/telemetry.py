"""Atomic read-only mirror of received frames; consumers never open the UART."""
import json
import os
from pathlib import Path
import threading
import time
import uuid
from collections import deque

from core.scheduling import set_current_thread_nice

class FrameMirror:
    def __init__(self, path):
        self.path = Path(path); self.frames = deque(maxlen=64)
        self.session = uuid.uuid4().hex; self.counter = 0; self.last_write = 0.
        self.dirty = False; self.error = ''
        self.port = ''
        self._lock = threading.Lock();self._write_lock = threading.Lock()
        self._wake = threading.Event();self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run,name='telemetry-mirror',daemon=True)
        self._thread.start()

    def reset(self):
        with self._lock:
            self.frames.clear();self.session=uuid.uuid4().hex;self.counter=0
            self.last_write=0.;self.dirty=False;self.error=''

    def add(self, raw):
        with self._lock:
            self.counter += 1
            # Keep serial RX cheap. Hex encoding and JSON construction belong
            # to the lower-priority mirror writer, not the control loop.
            self.frames.append({'id': self.counter, 'received_at': time.monotonic(), 'raw': bytes(raw)})
            self.dirty = True
        self._wake.set()

    def flush(self, port, force=False):
        with self._lock:self.port=str(port)
        if force:self._write(force=True)
        else:self._wake.set()

    def _run(self):
        set_current_thread_nice(6)
        while not self._stop.is_set():
            self._wake.wait(.2);self._wake.clear()
            if self._stop.is_set():break
            wait=max(0.,.2-(time.monotonic()-self.last_write))
            if wait and self._stop.wait(wait):break
            self._write()

    def _write(self,force=False):
        # Forced diagnostics and the background worker share one atomic temp
        # file. Serialize the entire snapshot/write so an older snapshot can
        # never replace a newer one or race its os.replace().
        with self._write_lock:self._write_serialized(force)

    def _write_serialized(self,force=False):
        now = time.monotonic()
        with self._lock:
            if not force and not self.dirty:return
            frames = [dict(item, raw=item['raw'].hex()) for item in self.frames]
            payload = {'schema': 1, 'session': self.session, 'pid': os.getpid(),
                       'port': self.port, 'updated_at': now, 'frames': frames}
            self.dirty=False
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temp = self.path.with_name(self.path.name + '.tmp')
            temp.write_text(json.dumps(payload, separators=(',', ':')), encoding='utf-8')
            os.replace(temp, self.path)
            self.last_write = now; self.error = ''
        except OSError as exc:
            # Observability must never interrupt the actual control loop.
            self.error = type(exc).__name__
            with self._lock:self.dirty=True

    def close(self):
        self._stop.set();self._wake.set()
        if self._thread.is_alive():self._thread.join(timeout=.5)
