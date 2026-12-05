"""Bounded, in-memory timing evidence; never writes files on control threads.

All timestamps use the board's monotonic clock. Camera timestamps describe
software capture completion, not hardware exposure. A periodic neutral-status
observation is not a command acknowledgement or a mechanical-stop measurement.
"""
from collections import Counter, deque
from datetime import datetime
import math
import threading
import time
import uuid


def _safe(value, depth=0):
    if depth > 5:
        return None
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        return value[:240]
    if isinstance(value, (tuple, list)):
        return [_safe(item, depth + 1) for item in value[:32]]
    if isinstance(value, dict):
        return {str(key)[:80]: _safe(item, depth + 1) for key, item in list(value.items())[:32]}
    return None


class AcceptanceEvidence:
    """Cheap producers plus explicit read-only snapshots for evidence collectors."""
    def __init__(self, capacity=2048, clock=time.monotonic):
        self.clock = clock
        self.capacity = max(32, min(8192, int(capacity)))
        self.session = uuid.uuid4().hex
        self.started_at = clock()
        self.wall_started_at = datetime.now().astimezone().isoformat()
        self._events = deque(maxlen=self.capacity)
        self._metrics = {}
        self._counts = Counter()
        self._sequence = 0
        self._lock = threading.Lock()

    def record(self, kind, at=None, metrics=None, **fields):
        """Append one small record without JSON, filesystem work or unbounded queues."""
        at = self.clock() if at is None else at
        row = {'kind': str(kind)[:64], 'at': _safe(float(at)), **_safe(fields)}
        measured = {key: float(value) for key, value in (metrics or {}).items()
                    if isinstance(value, (int, float)) and math.isfinite(value) and value >= 0}
        if measured:
            row['metrics'] = measured
        with self._lock:
            self._sequence += 1
            row['id'] = self._sequence
            self._events.append(row)
            self._counts[row['kind']] += 1
            for key, value in measured.items():
                self._metrics.setdefault(key, deque(maxlen=600)).append(value)
            return row['id']

    def snapshot(self, limit=120, after_id=0):
        if type(limit) is not int or not 0 <= limit <= 512:
            raise ValueError('证据条数应为0～512的整数')
        if type(after_id) is not int or after_id < 0:
            raise ValueError('证据游标应为非负整数')
        with self._lock:
            rows = list(self._events)
            sequence = self._sequence
            counts = dict(self._counts)
            values = {key: list(samples) for key, samples in self._metrics.items()}
        eligible = [row for row in rows if row['id'] > after_id]
        # Cursor readers receive the oldest unread batch, so pagination cannot
        # skip events. Initial viewers receive the most recent bounded window.
        selected = (eligible[:limit] if after_id else eligible[-limit:]) if limit else []
        metrics = {}
        for key, samples in values.items():
            samples.sort()
            metrics[key] = {'samples': len(samples),
                            'p50': samples[max(0, math.ceil(.50 * len(samples)) - 1)],
                            'p95': samples[max(0, math.ceil(.95 * len(samples)) - 1)],
                            'max': samples[-1]}
        return {'schema': 1, 'session': self.session, 'clock': 'board_time_monotonic',
                'capture_timestamp_kind': 'software_capture_completion',
                'started_at': self.started_at, 'wall_started_at': self.wall_started_at,
                'last_id': sequence, 'next_cursor': selected[-1]['id'] if selected else after_id,
                'first_retained_id': rows[0]['id'] if rows else None,
                'capacity': self.capacity, 'retained': len(rows),
                'evicted': max(0, sequence - len(rows)),
                'cursor_gap': max(0, rows[0]['id'] - after_id - 1) if rows and after_id else 0,
                'has_more': bool(selected and selected[-1]['id'] < sequence),
                'counts': counts, 'metrics_ms': metrics, 'events': [_safe(row) for row in selected],
                'quantile_method': 'nearest_rank; last_600_samples_per_metric',
                'mechanical_stop_at': None, 'mechanical_angle_measured': False,
                'feedback_caveat': '中位状态是后续串口观察，不是命令ACK或机械停稳证明'}
