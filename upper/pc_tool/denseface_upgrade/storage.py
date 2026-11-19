"""Additive dense-feature storage for the existing owners table.

Legacy 512-float fields and the length(embedding)=2048 constraint are untouched.
Construction and profile reads never create a database. Migration is explicit.
"""
from __future__ import annotations

from datetime import datetime
from contextlib import contextmanager, closing
import hashlib
import json
import logging
import os
from pathlib import Path
import sqlite3
from typing import Optional

import numpy as np

LOG = logging.getLogger(__name__)
DIMENSION = 128
DENSE_COLUMNS = (
    ('dense_embedding', 'BLOB'),
    ('dense_descriptor', 'TEXT'),
    ('dense_landmarks_json', 'TEXT'),
    ('dense_samples', 'INTEGER'),
    ('dense_sha256', 'TEXT'),
    ('dense_updated_at', 'TEXT'),
    ('dense_templates_json', 'TEXT'),
)


def normalized_vector(vector) -> np.ndarray:
    result = np.asarray(vector, dtype=np.float32).reshape(-1)
    if result.size != DIMENSION or not np.isfinite(result).all():
        raise ValueError('dense feature must contain 128 finite float values')
    norm = float(np.linalg.norm(result.astype(np.float64)))
    if not np.isfinite(norm) or norm <= 1e-12:
        raise ValueError('dense feature cannot be zero')
    return (result / norm).astype('<f4')


def _landmark_json(landmarks) -> str:
    if isinstance(landmarks, str):
        landmarks = json.loads(landmarks)
    points = np.asarray(landmarks, dtype=np.float32)
    if points.ndim != 2 or points.shape[0] <= 200 or points.shape[1] not in (2, 3):
        raise ValueError('dense landmarks require more than 200 two/three-dimensional points')
    if not np.isfinite(points).all():
        raise ValueError('dense landmarks contain non-finite coordinates')
    return json.dumps(points.tolist(), separators=(',', ':'), allow_nan=False)


def _canonical_template_body(descriptor, vectors):
    body = dict(descriptor=descriptor, vectors=vectors)
    canonical = json.dumps(body, ensure_ascii=False, sort_keys=True,
                           separators=(',', ':'), allow_nan=False)
    return body, canonical


def _templates_json(descriptor, templates, samples):
    if templates is None:
        return None
    vectors = list(templates)
    if not 1 <= len(vectors) <= min(5, int(samples)):
        raise ValueError('templates must contain 1 to 5 real sample features, not more than samples')
    normalized = []
    for vector in vectors:
        array = np.asarray(vector, dtype=np.float32).reshape(-1)
        if array.size != DIMENSION or not np.isfinite(array).all():
            raise ValueError('each template requires 128 finite values')
        norm = float(np.linalg.norm(array.astype(np.float64)))
        if not abs(norm - 1.) <= 1e-3:
            raise ValueError('each template must already be L2 normalized')
        normalized.append(normalized_vector(array).tolist())
    body, canonical = _canonical_template_body(descriptor, normalized)
    body['sha256'] = hashlib.sha256(canonical.encode('utf-8')).hexdigest()
    return json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def _read_templates(payload, descriptor, samples):
    content = json.loads(payload)
    if not isinstance(content, dict) or content.get('descriptor') != descriptor:
        raise ValueError('template descriptor does not match the centroid model')
    vectors = content.get('vectors')
    if not isinstance(vectors, list) or not 1 <= len(vectors) <= min(5, samples):
        raise ValueError('template count is not 1 to 5 actual samples')
    _, canonical = _canonical_template_body(content['descriptor'], vectors)
    if hashlib.sha256(canonical.encode('utf-8')).hexdigest() != content.get('sha256'):
        raise ValueError('template SHA256 does not match')
    result = []
    for vector in vectors:
        array = np.asarray(vector, dtype=np.float32).reshape(-1)
        if array.size != DIMENSION or not np.isfinite(array).all():
            raise ValueError('template feature is not 128 finite values')
        if not abs(float(np.linalg.norm(array.astype(np.float64))) - 1.) <= 1e-3:
            raise ValueError('template feature is not L2 normalized')
        result.append(np.ascontiguousarray(array, dtype='<f4'))
    return result


class DenseStore:
    def __init__(self, db_path):
        self.path = Path(db_path).expanduser().resolve()
        if not self.path.is_file():
            raise FileNotFoundError('existing identity database not found: %s' % self.path)
        self.last_issues = []

    @contextmanager
    def _connect(self, readonly=False):
        # mode=rw deliberately refuses to create a mistyped DB filename.
        mode = 'ro' if readonly else 'rw'
        connection = sqlite3.connect(self.path.as_uri() + '?mode=' + mode,
                                     uri=True, timeout=15)
        connection.row_factory = sqlite3.Row
        connection.execute('PRAGMA foreign_keys=ON')
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    @staticmethod
    def _columns(connection):
        return {row[1] for row in connection.execute('PRAGMA table_info(owners)')}

    def backup(self) -> Path:
        """SQLite backup includes committed WAL pages, unlike copying the .db file."""
        directory = self.path.parent / 'dense-backups'
        directory.mkdir(exist_ok=True)
        suffix = datetime.now().strftime('%Y%m%d-%H%M%S-%f')
        destination = directory / (self.path.name + '.' + suffix + '.bak')
        with destination.open('xb'):
            pass
        try:
            os.chmod(destination, 0o600)
            with self._connect(readonly=True) as source:
                with closing(sqlite3.connect(destination)) as target:
                    source.backup(target)
        except Exception:
            destination.unlink(missing_ok=True)
            raise
        return destination

    def migrate(self) -> Optional[Path]:
        with self._connect(readonly=True) as connection:
            columns = self._columns(connection)
        if not {'owner_id', 'name', 'embedding'}.issubset(columns):
            raise ValueError('database does not contain the original owners schema')
        if all(name in columns for name, _ in DENSE_COLUMNS):
            return None
        backup_path = self.backup()
        with self._connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            columns = self._columns(connection)
            for name, sql_type in DENSE_COLUMNS:
                if name not in columns:
                    connection.execute('ALTER TABLE owners ADD COLUMN %s %s' % (name, sql_type))
        return backup_path

    def profiles(self, descriptor):
        if not isinstance(descriptor, str) or not descriptor.strip():
            raise ValueError('a nonempty dense descriptor is required')
        self.last_issues = []
        with self._connect(readonly=True) as connection:
            if not {name for name, _ in DENSE_COLUMNS}.issubset(self._columns(connection)):
                self.last_issues.append('dense schema has not been migrated')
                return []
            rows = connection.execute(
                'SELECT owner_id,name,dense_embedding,dense_sha256,dense_samples,dense_templates_json '
                'FROM owners WHERE dense_descriptor=? AND dense_embedding IS NOT NULL ORDER BY owner_id',
                (descriptor,),
            ).fetchall()
        profiles = []
        for row in rows:
            try:
                blob = bytes(row['dense_embedding'])
                if len(blob) != DIMENSION * 4:
                    raise ValueError('feature byte length is not 512')
                if hashlib.sha256(blob).hexdigest() != row['dense_sha256']:
                    raise ValueError('feature SHA256 does not match')
                vector = np.frombuffer(blob, dtype='<f4').copy()
                if not np.isfinite(vector).all():
                    raise ValueError('feature is not finite')
                norm = float(np.linalg.norm(vector))
                if not abs(norm - 1.) <= 1e-3:
                    raise ValueError('feature is not L2 normalized')
                samples = row['dense_samples']
                if isinstance(samples, bool) or not isinstance(samples, int) or not 1 <= samples <= 100:
                    raise ValueError('feature sample count is invalid')
                base = dict(owner_id=row['owner_id'], name=row['name'], vector=vector,
                            samples=int(samples), descriptor=descriptor)
                profiles.append(base)
            except (ValueError, TypeError, OverflowError) as exc:
                issue = '%s: %s' % (row['owner_id'], exc)
                self.last_issues.append(issue)
                LOG.warning('Dense profile rejected: %s', issue)
                continue
            if row['dense_templates_json']:
                try:
                    for index, template in enumerate(_read_templates(row['dense_templates_json'], descriptor, samples)):
                        profiles.append(dict(base, vector=template, template_index=index))
                except (ValueError, TypeError, OverflowError) as exc:
                    issue = '%s templates: %s' % (row['owner_id'], exc)
                    self.last_issues.append(issue)
                    LOG.warning('Dense templates rejected; centroid retained: %s', issue)
        return profiles

    def save_dense(self, owner_id, vector, descriptor, landmarks, samples, db=None, templates=None):
        """Update an existing identity. A supplied db owns commit/rollback.

        This lets enrollment insert legacy metadata and dense features in one
        transaction; feature extraction must finish before starting that transaction.
        """
        if not isinstance(owner_id, str) or not owner_id.strip():
            raise ValueError('owner_id is required')
        if not isinstance(descriptor, str) or not descriptor.strip():
            raise ValueError('a nonempty dense descriptor is required')
        if isinstance(samples, bool) or not isinstance(samples, (int, np.integer)) or not 1 <= samples <= 100:
            raise ValueError('samples must describe 1 to 100 actual accepted images')
        payload = normalized_vector(vector).tobytes()
        points_json = _landmark_json(landmarks)
        templates_json = _templates_json(descriptor, templates, samples)
        values = (payload, descriptor, points_json, int(samples), hashlib.sha256(payload).hexdigest(),
                  datetime.now().isoformat(timespec='seconds'), templates_json, owner_id)

        def update(connection):
            if not {name for name, _ in DENSE_COLUMNS}.issubset(self._columns(connection)):
                raise ValueError('run dense schema migration before saving dense features')
            cursor = connection.execute(
                'UPDATE owners SET dense_embedding=?,dense_descriptor=?,dense_landmarks_json=?,dense_samples=?,'
                'dense_sha256=?,dense_updated_at=?,dense_templates_json=? WHERE owner_id=?', values)
            if cursor.rowcount != 1:
                raise ValueError('owner_id does not exist: %s' % owner_id)
        if db is not None:
            update(db)
        else:
            with self._connect() as connection:
                update(connection)

