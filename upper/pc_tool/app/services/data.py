"""数据服务：SQLite 门面 + 后台轮询缓存。

解决的现象：首页每 2s、面部管理页每次刷新都在 **UI 线程** 里
`Store.connect()`（带 busy_timeout=15s）+ 查询，数据库一被锁住界面就长时间无响应。
现在所有读都走后台线程 + 缓存，UI 线程只取内存里的 list。
"""
from __future__ import annotations

import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import List, Optional

from core.config import Config
from core.scheduling import set_current_thread_nice

POLL_INTERVAL = 3.0


def open_store(config: Config):
    from opi_host.db import Store

    return Store(config.output_dir())


class DataFacade:
    """界面只跟这个门面打交道；数据库异常全部在这里兜住，不让界面崩。"""

    def __init__(self, config: Config, on_error=None) -> None:
        self.config = config
        self._on_error = on_error or (lambda message: None)
        self.store = open_store(config)
        self.root: Path = config.output_dir()
        self._lock = threading.Lock()
        self._events: List[object] = []
        self._owners: List[object] = []
        self._vectors: List[tuple] = []
        self._strangers: List[dict] = []
        self._stranger_summaries = []
        self._cache_revision = 0
        self._request_revision = 0
        self._wake = threading.Event()
        self._dirty = True
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.last_poll_ms = 0.0
        self.poll_failures = 0
        self._ensure_history_schema()

    def _ensure_history_schema(self) -> None:
        with self.store.connect() as db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS dialog_history(
              id INTEGER PRIMARY KEY AUTOINCREMENT,event_time TEXT NOT NULL,
              role TEXT NOT NULL CHECK(role IN ('user','assistant')),content TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS idx_dialog_time ON dialog_history(event_time);
            CREATE TABLE IF NOT EXISTS maintenance(key TEXT PRIMARY KEY,value TEXT NOT NULL);
            """)

    # ---------- 生命周期 ----------
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="data-poll", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._thread = None

    def _run(self) -> None:
        set_current_thread_nice(5)
        self.cleanup_retention()
        while not self._stop.is_set():
            if self._dirty:
                self._reload()
            self._wake.wait(POLL_INTERVAL);self._wake.clear()

    def _reload(self) -> None:
        import time

        started = time.perf_counter()
        with self._lock:request_revision=self._request_revision
        try:
            events = self.store.recent_events(200)
            owners = self.store.owner_records()
            # 识别用的 (owner_id, name, 512 维特征)，同样只在后台线程读
            vectors = self.store.load_owners()
            # 陌生人档案：识别线程用它把"同一个人的多次抓拍"并成一条
            strangers = self.store.stranger_records(200)
            summaries = self.store.stranger_summaries(200)
        except Exception as exc:
            self.poll_failures += 1
            self._on_error("数据库查询失败：%s" % exc)
            with self._lock:self._dirty=True
            return
        with self._lock:
            self._events = events
            self._owners = owners
            self._vectors = vectors
            self._strangers = strangers
            self._stranger_summaries = summaries
            self._dirty = self._request_revision!=request_revision
            self._cache_revision += 1
            if self._dirty:self._wake.set()
        self.last_poll_ms = (time.perf_counter() - started) * 1000.0

    def refresh(self) -> None:
        """写操作后调用：让后台线程尽快刷新缓存（UI 线程不做 IO）。"""
        with self._lock:
            self._request_revision+=1;self._dirty=True
        self._wake.set()

    @property
    def cache_revision(self):
        with self._lock:return self._cache_revision

    def management_snapshot(self,limit=200):
        with self._lock:
            return dict(owners=list(self._owners),events=list(self._events[:limit]),
                        strangers=list(self._stranger_summaries[:limit]),revision=self._cache_revision)

    def face_detail(self,kind,identifier):
        """Read-only details; the viewer calls this only from its worker."""
        from .face_details import FaceDetailsService
        return FaceDetailsService(self.store.path,self.root).load(kind,identifier)

    # ---------- 读（UI 线程安全：只读内存） ----------
    def events(self, limit: int = 60) -> List[object]:
        with self._lock:
            return list(self._events[:limit])

    def owners(self) -> List[object]:
        with self._lock:
            return list(self._owners)

    def owner_vectors(self) -> List[tuple]:
        """住户特征（owner_id, name, vector, descriptor），供识别线程做余弦比对。"""
        with self._lock:
            return list(self._vectors)

    def stranger_records(self) -> List[dict]:
        """陌生人档案（含 512 维特征），供识别线程做"同一个人"归并。"""
        with self._lock:
            return list(self._strangers)

    def stranger_summaries(self, limit: int = 200) -> List[object]:
        """按人聚合的陌生人列表（界面用；走后台线程读，失败返回空表）。"""
        with self._lock:return list(self._stranger_summaries[:limit])

    def recent_events(self, limit: int = 200) -> List[object]:
        return self.events(limit)

    def backend_summary(self,**period):
        """Internal live snapshot for dialogue; bypasses the UI polling cache.

        Read errors propagate so zero is never substituted for unavailable data.
        No summary endpoint or new front-end panel is exposed.
        """
        from .backend_summary import read_summary
        return read_summary(self.store.path,self.config.storage.retention_days,
                            self.weapon_retention_days(),**period)

    def security_stats(self, days: int = 3) -> dict:
        """Return factual security counts for voice queries.

        A confirmed stranger is counted by ``stranger_id``.  Events without an
        id are reported as unmerged detections, never guessed to be distinct
        people.  Suspicious people are a separate, explicit classification;
        strangers are not silently treated as suspicious.
        """
        requested_days = max(1, int(days))
        retention_days = int(getattr(self.config.storage, 'retention_days', 30))
        days = min(requested_days, retention_days)
        cutoff = datetime.now() - timedelta(days=days)
        rows = self._guard(lambda: self._events_since(cutoff), [])
        stranger_ids = set()
        suspicious_ids = set()
        stranger_events = 0
        unmerged_events = 0
        suspicious_events = 0
        weapon_events = 0
        weapon_review_events = 0

        def value(row, name, default=""):
            try:
                item = row[name]
            except (KeyError, IndexError, TypeError):
                item = getattr(row, name, default)
            return default if item is None else item

        for row in rows:
            raw_time = str(value(row, "event_time", "")).strip()
            try:
                occurred = datetime.fromisoformat(raw_time.replace("Z", "+00:00"))
                if occurred.tzinfo is not None:
                    occurred = occurred.astimezone().replace(tzinfo=None)
            except ValueError:
                continue
            if occurred < cutoff:
                continue
            kind = str(value(row, "kind", "")).strip().lower()
            weapon_events += int(kind=='weapon')
            weapon_review_events += int(kind=='weapon_review')
            stranger_id = str(value(row, "stranger_id", "")).strip()
            if kind in {"stranger", "unrecognized"}:
                stranger_events += 1
                if stranger_id:
                    stranger_ids.add(stranger_id)
                else:
                    unmerged_events += 1
            if kind in {"suspicious", "suspect"}:
                suspicious_events += 1
                identity = stranger_id or str(value(row, "owner_id", "")).strip()
                identity = identity or str(value(row, "name", "")).strip()
                if identity:
                    suspicious_ids.add(identity)
        with self.store.connect() as db:
            marked=db.execute("""SELECT stranger_id FROM strangers
                WHERE COALESCE(last_seen,created_at)>=?
                  AND (description LIKE '%可疑%' OR lower(description) LIKE '%suspicious%')""",
                (cutoff.isoformat(timespec='seconds'),)).fetchall()
        for row in marked:
            suspicious_ids.add(str(row['stranger_id']))
        if suspicious_ids:
            suspicious_events=sum(1 for row in rows if str(value(row,'stranger_id','')) in suspicious_ids)
        return {
            "days": days,
            "requested_days": requested_days,
            "retention_days": retention_days,
            "stranger_people": len(stranger_ids),
            "stranger_events": stranger_events,
            "unmerged_events": unmerged_events,
            "suspicious_people": len(suspicious_ids),
            "suspicious_events": suspicious_events,
            "weapon_events": weapon_events,
            "weapon_review_events": weapon_review_events,
            "weapon_retention_days": self.weapon_retention_days(),
            "truncated": False,
        }

    def _events_since(self, cutoff):
        with self.store.connect() as db:
            return db.execute("SELECT * FROM events WHERE event_time>=? ORDER BY id DESC",
                              (cutoff.isoformat(timespec='seconds'),)).fetchall()

    def record_dialog(self, role: str, content: str) -> bool:
        if role not in ('user','assistant') or not (content or '').strip(): return False
        return bool(self._guard(lambda: self._insert_dialog(role,content.strip()), False))

    def _insert_dialog(self, role, content):
        with self.store.connect() as db:
            db.execute("INSERT INTO dialog_history(event_time,role,content) VALUES(?,?,?)",
                       (datetime.now().isoformat(timespec='seconds'),role,content))
        return True

    def cleanup_retention(self, force: bool = False) -> dict:
        """Delete recognition/dialog records outside the rolling retention window."""
        days=int(getattr(self.config.storage,'retention_days',30))
        cutoff=datetime.now()-timedelta(days=days)
        weapon_cutoff=datetime.now()-timedelta(days=self.weapon_retention_days())
        with self.store.connect() as db:
            row=db.execute("SELECT value FROM maintenance WHERE key='retention_cleanup'").fetchone()
            if row and not force:
                try:
                    if datetime.now()-datetime.fromisoformat(row['value']) < timedelta(hours=24):
                        return {'skipped':True,'days':days}
                except ValueError: pass
            criteria="(kind IN ('weapon','weapon_review') AND event_time<?) OR (kind NOT IN ('weapon','weapon_review') AND event_time<?)"
            cutoffs=(weapon_cutoff.isoformat(timespec='seconds'),cutoff.isoformat(timespec='seconds'))
            old_events=db.execute("SELECT snap_path FROM events WHERE "+criteria,cutoffs).fetchall()
            old_strangers=db.execute("""SELECT face_path,body_path,source_path FROM strangers s
                WHERE COALESCE(last_seen,created_at)<? AND NOT EXISTS(
                  SELECT 1 FROM events e WHERE e.stranger_id=s.stranger_id AND e.event_time>=?)""",
                (cutoff.isoformat(timespec='seconds'),cutoff.isoformat(timespec='seconds'))).fetchall()
            self.store._backup()
            removed_events=db.execute("DELETE FROM events WHERE "+criteria,cutoffs).rowcount
            removed_memories=db.execute("DELETE FROM memories WHERE event_time<?",(cutoff.isoformat(timespec='seconds'),)).rowcount
            removed_dialog=db.execute("DELETE FROM dialog_history WHERE event_time<?",(cutoff.isoformat(timespec='seconds'),)).rowcount
            removed_strangers=db.execute("""DELETE FROM strangers WHERE COALESCE(last_seen,created_at)<?
                AND NOT EXISTS(SELECT 1 FROM events e WHERE e.stranger_id=strangers.stranger_id)""",
                (cutoff.isoformat(timespec='seconds'),)).rowcount
            db.execute("INSERT INTO maintenance(key,value) VALUES('retention_cleanup',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                       (datetime.now().isoformat(timespec='seconds'),))
            referenced=set()
            for table,column in [('events','snap_path'),('owners','photo_path'),('strangers','face_path'),
                                 ('strangers','body_path'),('strangers','source_path')]:
                referenced.update(str(row[0]) for row in db.execute(
                    'SELECT %s FROM %s WHERE %s IS NOT NULL' % (column,table,column)).fetchall())
        candidates=[]
        candidates += [row['snap_path'] for row in old_events if row['snap_path']]
        for row in old_strangers:
            candidates += [row[name] for name in ('face_path','body_path','source_path') if row[name]]
        removed_files=0
        root=self.root.resolve()
        for item in set(candidates):
            if str(item) in referenced:continue
            path=(self.root/item).resolve() if not Path(item).is_absolute() else Path(item).resolve()
            try:path.relative_to(root)
            except ValueError:continue
            if path.is_file():
                try:path.unlink();removed_files+=1
                except OSError:pass
        return {'skipped':False,'days':days,'events':removed_events,'memories':removed_memories,
                'dialog':removed_dialog,'strangers':removed_strangers,'files':removed_files}

    def owner_records(self) -> List[object]:
        return self.owners()

    def load_owners(self) -> List[tuple]:
        return self.owners()

    # ---------- 写 ----------
    def _guard(self, action, default):
        try:
            return action()
        except Exception as exc:
            self._on_error("数据库操作失败：%s" % exc)
            return default

    def delete_owner(self, owner_id: str) -> bool:
        ok = bool(self._guard(lambda: (self.store.delete_owner(owner_id), True)[1], False))
        self.refresh()
        return ok

    def update_profile(self, owner_id: str, name: str, gender: str, phone: str) -> bool:
        ok = bool(
            self._guard(lambda: (self.store.update_owner_profile(owner_id, name, gender, phone), True)[1], False)
        )
        self.refresh()
        return ok

    def save_owner(self, owner_id, name, vector, gender="", phone="", photo_path=None) -> bool:
        ok = bool(
            self._guard(
                lambda: (self.store.save_owner(owner_id, name, vector, gender, phone, photo_path), True)[1],
                False,
            )
        )
        self.refresh()
        return ok

    def archive(self, frame, prefix: str) -> Optional[str]:
        return self._guard(lambda: self.store.archive(frame, prefix), None)

    def weapon_retention_days(self):
        from safety_yolov8.config import load_config
        return int(load_config(self.config.root_dir())['event_retention_days'])

    def has_event(self,event_id):
        # Do not hide database errors here: the outbox must retry, not lose events.
        return self.store.has_event(event_id)

    def weapon_events(self,limit=100,include_review=False):
        return [dict(row) for row in self.store.weapon_events(limit,include_review)]

    def add_event(self, kind: str, owner_id=None, name=None, score=0.0, snap_path=None,
                  stranger_id=None,event_id=None) -> bool:
        """写一条识别历史（认出住户 / 陌生人 / 登记），面部管理页据此显示"采集时间"。"""
        ok=bool(
            self._guard(
                lambda: (
                    self.store.add_event(kind, owner_id=owner_id, name=name, score=score,
                                         snap_path=snap_path, stranger_id=stranger_id,event_id=event_id),
                    True,
                )[1],
                False,
            )
        )
        if ok:self.refresh()
        return ok

    def add_stranger(self, stranger_id, vector, paths=(), description="", prompt="",
                     descriptor="") -> bool:
        """为"确认过的陌生人"建档（此后同一人的抓拍只累加 hits）。"""
        ok=bool(
            self._guard(
                lambda: (
                    self.store.add_stranger(stranger_id, vector, paths, description, prompt,
                                            descriptor=descriptor),
                    True,
                )[1],
                False,
            )
        )
        if ok:self.refresh()
        return ok

    def touch_stranger(self, stranger_id, face_path=None, score=0.0) -> bool:
        ok=bool(
            self._guard(lambda: (self.store.touch_stranger(stranger_id, face_path, score), True)[1], False)
        )
        if ok:self.refresh()
        return ok
