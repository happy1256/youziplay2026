"""Durable SQLite store for identities, images and recognition history.

Table semantics are unchanged (owners / strangers / events / memories, SHA256
integrity, WAL, .bak backup before writes, foreign keys). What was ADDED is
identity bookkeeping for strangers: the previous build called add_stranger()
nowhere, so every stranger produced an `unrecognized` event with an empty
stranger_id and no way to tell whether two captures were the same person.

New columns (added by migration, old rows keep working):
  strangers.hits        how many times this stranger was seen
  strangers.last_seen   last capture time
  strangers.descriptor  embedding algorithm version
"""
from __future__ import annotations

import hashlib
import re
import shutil
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

import numpy as np

from .vision_embedding import EMBED_DIM

STRANGER_COLUMNS = (
    ("hits", "INTEGER NOT NULL DEFAULT 0"),
    ("last_seen", "TEXT"),
    ("descriptor", "TEXT NOT NULL DEFAULT ''"),
)


class Store:
    def __init__(self, root: Path):
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / "opi_host.db"
        self.snap_root = self.root / "snaps"
        self.snap_root.mkdir(exist_ok=True)
        self._initialize()

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=15)
        try:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=FULL")
            with db:
                yield db
        finally:
            db.close()

    def _initialize(self):
        with self.connect() as db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS owners(owner_id TEXT PRIMARY KEY,name TEXT NOT NULL,gender TEXT NOT NULL DEFAULT '',phone TEXT NOT NULL DEFAULT '',photo_path TEXT,
              embedding BLOB NOT NULL,embedding_sha256 TEXT NOT NULL,created_at TEXT NOT NULL,updated_at TEXT NOT NULL,CHECK(length(embedding)=2048));
            CREATE TABLE IF NOT EXISTS strangers(id INTEGER PRIMARY KEY AUTOINCREMENT,stranger_id TEXT UNIQUE NOT NULL,
              event_time TEXT NOT NULL,face_path TEXT,body_path TEXT,source_path TEXT,embedding BLOB NOT NULL,
              embedding_sha256 TEXT NOT NULL,description TEXT,sketch_prompt TEXT,created_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY AUTOINCREMENT,event_time TEXT NOT NULL,
              kind TEXT NOT NULL CHECK(kind IN ('owner','stranger','unrecognized','system')),owner_id TEXT,name TEXT,
              stranger_id TEXT,score REAL NOT NULL DEFAULT 0 CHECK(score BETWEEN 0 AND 1),snap_path TEXT,
              FOREIGN KEY(owner_id) REFERENCES owners(owner_id) ON DELETE SET NULL,
              FOREIGN KEY(stranger_id) REFERENCES strangers(stranger_id) ON DELETE SET NULL);
            CREATE TABLE IF NOT EXISTS memories(id INTEGER PRIMARY KEY AUTOINCREMENT,event_time TEXT NOT NULL,
              owner_id TEXT,kind TEXT NOT NULL,content TEXT NOT NULL,FOREIGN KEY(owner_id) REFERENCES owners(owner_id));
            CREATE INDEX IF NOT EXISTS idx_events_time ON events(event_time); CREATE INDEX IF NOT EXISTS idx_events_kind ON events(kind);
            """)
            self._migrate_columns(db)
        self._migrate_weapon_events()

    def _migrate_weapon_events(self):
        """Transactional events-only migration; identity tables are untouched."""
        with self.connect() as db:
            sql=db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='events'").fetchone()[0]
            if "'weapon'" not in sql or "'weapon_review'" not in sql:
                backup=self.path.with_suffix('.pre-weapon.db.bak')
                if not backup.exists():
                    target=sqlite3.connect(backup)
                    try:db.backup(target)
                    finally:target.close()
                indexes=[row[0] for row in db.execute(
                    "SELECT sql FROM sqlite_master WHERE type='index' AND tbl_name='events' AND sql IS NOT NULL")]
                upgraded=re.sub(r'CHECK\s*\(\s*kind\s+IN\s*\((.*?)\)\s*\)',
                    lambda m:"CHECK(kind IN ("+m.group(1)+",'weapon','weapon_review'))",sql,flags=re.I|re.S)
                upgraded=re.sub(r'CREATE TABLE\s+(?:IF NOT EXISTS\s+)?["`\[]?events["`\]]?',
                                 'CREATE TABLE events_upgrade',upgraded,count=1,flags=re.I)
                if "'weapon'" not in upgraded:raise ValueError('Unsupported events schema; refusing destructive migration')
                db.execute('BEGIN IMMEDIATE')
                db.execute(upgraded)
                columns=','.join('"'+row[1]+'"' for row in db.execute('PRAGMA table_info(events)'))
                db.execute('INSERT INTO events_upgrade('+columns+') SELECT '+columns+' FROM events')
                db.execute('DROP TABLE events')
                db.execute('ALTER TABLE events_upgrade RENAME TO events')
                for index in indexes:db.execute(index)
            columns={row[1] for row in db.execute('PRAGMA table_info(events)')}
            if 'event_id' not in columns:db.execute('ALTER TABLE events ADD COLUMN event_id TEXT')
            db.execute('CREATE UNIQUE INDEX IF NOT EXISTS idx_events_event_id ON events(event_id)')

    @staticmethod
    def _migrate_columns(db) -> None:
        owner_columns = {row[1] for row in db.execute("PRAGMA table_info(owners)")}
        for name, definition in (
            ("gender", "TEXT NOT NULL DEFAULT ''"),
            ("phone", "TEXT NOT NULL DEFAULT ''"),
            ("photo_path", "TEXT"),
            ("descriptor", "TEXT NOT NULL DEFAULT 'pixel32x16-v1'"),
        ):
            if name not in owner_columns:
                db.execute("ALTER TABLE owners ADD COLUMN %s %s" % (name, definition))
        stranger_columns = {row[1] for row in db.execute("PRAGMA table_info(strangers)")}
        for name, definition in STRANGER_COLUMNS:
            if name not in stranger_columns:
                db.execute("ALTER TABLE strangers ADD COLUMN %s %s" % (name, definition))
        try:
            db.execute("CREATE INDEX IF NOT EXISTS idx_events_stranger ON events(stranger_id)")
            db.execute("CREATE INDEX IF NOT EXISTS idx_strangers_seen ON strangers(last_seen)")
        except sqlite3.Error:
            pass

    # ------------------------------------------------------------ helpers
    @staticmethod
    def validate_vector(vector):
        vector = np.asarray(vector, dtype=np.float32).reshape(-1)
        if vector.size != EMBED_DIM or not np.isfinite(vector).all():
            raise ValueError("embedding must contain 512 finite values")
        return vector

    def _backup(self):
        if self.path.exists():
            shutil.copy2(self.path, self.path.with_suffix(".db.bak"))

    @staticmethod
    def _descriptor(row) -> str:
        try:
            return row["descriptor"] or ""
        except (IndexError, KeyError):
            return ""

    # ------------------------------------------------------------ owners
    def save_owner(self, owner_id, name, vector, gender="", phone="", photo_path=None, descriptor=""):
        if not owner_id or not name:
            raise ValueError("owner ID and name are required")
        vector = self.validate_vector(vector)
        payload = vector.tobytes()
        now = datetime.now().isoformat(timespec="seconds")
        self._backup()
        with self.connect() as db:
            db.execute(
                """INSERT INTO owners(owner_id,name,gender,phone,photo_path,embedding,embedding_sha256,created_at,updated_at,descriptor)
                   VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(owner_id) DO UPDATE SET name=excluded.name,gender=excluded.gender,
                   phone=excluded.phone,photo_path=COALESCE(excluded.photo_path,owners.photo_path),
                   embedding=excluded.embedding,embedding_sha256=excluded.embedding_sha256,updated_at=excluded.updated_at,
                   descriptor=excluded.descriptor""",
                (owner_id, name, gender, phone, photo_path, payload, hashlib.sha256(payload).hexdigest(),
                 now, now, descriptor or "pixel32x16-v1"),
            )

    def owner_records(self):
        with self.connect() as db:
            rows = db.execute("SELECT * FROM owners ORDER BY owner_id").fetchall()
        result = []
        for row in rows:
            payload = bytes(row["embedding"])
            if hashlib.sha256(payload).hexdigest() != row["embedding_sha256"]:
                raise ValueError("integrity failed: %s" % row["owner_id"])
            record = dict(row)
            record["embedding"] = self.validate_vector(np.frombuffer(payload, "<f4"))
            result.append(record)
        return result

    def load_owners(self):
        """(owner_id, name, vector, descriptor) — descriptor 决定能不能参与比对。"""
        with self.connect() as db:
            rows = db.execute("SELECT * FROM owners ORDER BY owner_id").fetchall()
        result = []
        for row in rows:
            payload = bytes(row["embedding"])
            if hashlib.sha256(payload).hexdigest() != row["embedding_sha256"]:
                raise ValueError("integrity failed: %s" % row["owner_id"])
            descriptor = self._descriptor(row) or "pixel32x16-v1"
            result.append(
                (row["owner_id"], row["name"], self.validate_vector(np.frombuffer(payload, "<f4")), descriptor)
            )
        return result

    def delete_owner(self, owner_id):
        self._backup()
        with self.connect() as db:
            db.execute("DELETE FROM owners WHERE owner_id=?", (owner_id,))

    def update_owner_profile(self, owner_id, name, gender, phone, photo_path=None):
        self._backup()
        with self.connect() as db:
            db.execute(
                "UPDATE owners SET name=?,gender=?,phone=?,photo_path=COALESCE(?,photo_path),updated_at=? WHERE owner_id=?",
                (name, gender, phone, photo_path, datetime.now().isoformat(timespec="seconds"), owner_id),
            )

    # ------------------------------------------------------------ strangers
    def add_stranger(self, stranger_id, vector, paths=(), description="", prompt="", descriptor=""):
        vector = self.validate_vector(vector)
        now = datetime.now()
        payload = vector.tobytes()
        values = (
            stranger_id,
            now.strftime("%Y-%m-%d %H:%M"),
            *(list(paths) + [None] * 3)[:3],
            payload,
            hashlib.sha256(payload).hexdigest(),
            description,
            prompt,
            now.isoformat(timespec="seconds"),
        )
        with self.connect() as db:
            db.execute(
                "INSERT INTO strangers(stranger_id,event_time,face_path,body_path,source_path,embedding,"
                "embedding_sha256,description,sketch_prompt,created_at,hits,last_seen,descriptor) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,1,?,?)",
                values + (now.isoformat(timespec="seconds"), descriptor),
            )
        return stranger_id

    def stranger_records(self, limit=200):
        """全部陌生人档案（含特征），供聚类与"同一个人"归并使用。"""
        with self.connect() as db:
            rows = db.execute(
                "SELECT * FROM strangers ORDER BY COALESCE(last_seen, created_at) DESC LIMIT ?", (limit,)
            ).fetchall()
        result = []
        for row in rows:
            record = dict(row)
            payload = bytes(row["embedding"])
            record["embedding_ok"] = hashlib.sha256(payload).hexdigest() == row["embedding_sha256"]
            record["descriptor"] = self._descriptor(row)
            try:
                record["embedding"] = self.validate_vector(np.frombuffer(payload, "<f4"))
            except ValueError:
                record["embedding"] = None
            result.append(record)
        return result

    def touch_stranger(self, stranger_id, face_path=None, score=0.0):
        """同一人再次出现：累加 hits、刷新 last_seen，不新建档案。"""
        now = datetime.now().isoformat(timespec="seconds")
        with self.connect() as db:
            db.execute(
                "UPDATE strangers SET hits=COALESCE(hits,0)+1, last_seen=?, "
                "face_path=COALESCE(?, face_path), event_time=? WHERE stranger_id=?",
                (now, face_path, datetime.now().strftime("%Y-%m-%d %H:%M"), stranger_id),
            )

    def update_stranger_ai(self, stranger_id, description, prompt):
        with self.connect() as db:
            db.execute(
                "UPDATE strangers SET description=?,sketch_prompt=? WHERE stranger_id=?",
                (description, prompt, stranger_id),
            )

    # ------------------------------------------------------------ events
    def has_event(self,event_id):
        with self.connect() as db:
            return db.execute('SELECT 1 FROM events WHERE event_id=?',(event_id,)).fetchone() is not None

    def weapon_events(self,limit=100,include_review=False):
        kinds=('weapon','weapon_review') if include_review else ('weapon',)
        with self.connect() as db:
            return db.execute('SELECT id,event_id,event_time,kind,name,score,snap_path FROM events WHERE kind IN ('+
                ','.join('?' for _ in kinds)+') ORDER BY id DESC LIMIT ?',(*kinds,max(1,min(500,int(limit))))).fetchall()

    def add_event(self, kind, owner_id=None, name=None, score=0, snap_path=None, stranger_id=None,event_id=None):
        with self.connect() as db:
            db.execute(
                "INSERT INTO events(event_time,kind,owner_id,name,stranger_id,score,snap_path,event_id) VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(event_id) DO NOTHING",
                (datetime.now().isoformat(timespec="seconds"), kind, owner_id, name, stranger_id,
                 float(score), snap_path,event_id),
            )

    def recent_events(self, limit=200):
        with self.connect() as db:
            return db.execute("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,)).fetchall()

    def events_for_stranger(self, stranger_id, limit=20):
        with self.connect() as db:
            return db.execute(
                "SELECT * FROM events WHERE stranger_id=? ORDER BY id DESC LIMIT ?",
                (stranger_id, limit),
            ).fetchall()

    def stranger_summaries(self, limit=200):
        """按人聚合的历史：每个陌生人一行（次数 / 首末时间 / 最近抓拍 / 关联事件数）。"""
        with self.connect() as db:
            rows = db.execute(
                """SELECT s.stranger_id, s.face_path, s.description, s.hits, s.last_seen, s.created_at,
                          COUNT(e.id) AS events, MIN(e.event_time) AS first_event, MAX(e.event_time) AS last_event
                   FROM strangers s LEFT JOIN events e ON e.stranger_id = s.stranger_id
                   GROUP BY s.stranger_id
                   ORDER BY COALESCE(s.last_seen, s.created_at) DESC LIMIT ?""",
                (limit,),
            ).fetchall()
        return rows

    def archive(self, frame, prefix, source=""):
        now = datetime.now()
        folder = self.snap_root / now.strftime("%Y%m%d")
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / ("%s_%s.jpg" % (now.strftime("%H%M%S_%f"), prefix))
        import cv2

        if not cv2.imwrite(str(path), frame, [cv2.IMWRITE_JPEG_QUALITY, 92]):
            raise OSError("cannot write %s" % path)
        return str(path.relative_to(self.root))
