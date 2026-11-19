#!/usr/bin/env python3
"""Re-extract dense identity features from existing enrollment photographs.

Default is read-only dry-run. No legacy fields are replaced. An archived single
photo remains one sample; missing/ambiguous/poor images require fresh enrollment.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import sys

import numpy as np

PACKAGE_ROOT = Path(__file__).resolve().parents[1]
if str(PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(PACKAGE_ROOT))

from denseface_upgrade.storage import DenseStore, DENSE_COLUMNS, normalized_vector


def candidate_photos(db_path, record, application_root):
    """Keep exact owner-to-photo association; never choose an arbitrary face image."""
    candidates = []
    value = record.get('photo_path')
    if value:
        photo = Path(value).expanduser()
        if photo.is_absolute():
            candidates.append(photo)
        else:
            candidates.extend((db_path.parent / photo, application_root / photo))
    archive = db_path.parent / 'snaps'
    suffix = '_enroll_%s.jpg' % record['owner_id']
    dense_suffix = re.compile(r'_dense_enroll_' + re.escape(str(record['owner_id'])) + r'_[0-4]\.jpg$')
    if archive.is_dir():
        candidates.extend(sorted((p for p in archive.glob('*/*.jpg')
                                  if p.name.endswith(suffix) or dense_suffix.search(p.name)),
                                 reverse=True))
    found = []; seen = set()
    for photo in candidates:
        resolved = photo.resolve()
        if resolved.is_file() and resolved not in seen:
            seen.add(resolved); found.append(resolved)
    return found


def prepare_profile(pipeline, photos, min_consistency=.35):
    """Return a genuine accepted-image mean, with auditable reasons for rejects."""
    import cv2
    accepted = []; seen = set(); rejected = []
    for photo in photos:
        try:
            image = cv2.imdecode(np.fromfile(str(photo), dtype=np.uint8), cv2.IMREAD_COLOR)
            if image is None:
                raise ValueError('image cannot be decoded')
            digest = hashlib.sha256(image.tobytes()).hexdigest()
            if digest in seen:
                rejected.append(dict(photo=str(photo), reason='duplicate pixels; not an extra sample'))
                continue
            seen.add(digest)
            samples = pipeline.extract(image)
            if len(samples) != 1:
                raise ValueError('expected exactly one face, detected %d' % len(samples))
            sample = samples[0]
            if not sample.quality.ok or sample.vector is None:
                raise ValueError('quality rejected: %s' % sample.quality.reason)
            vector = normalized_vector(sample.vector)
            accepted.append((photo, sample, vector))
            if len(accepted) >= 5:
                break
        except Exception as exc:
            rejected.append(dict(photo=str(photo), reason=str(exc)))
    if not accepted:
        return None, rejected
    if len(accepted) > 1:
        matrix = np.stack([item[2] for item in accepted])
        pairwise = matrix @ matrix.T
        pairwise[np.eye(len(accepted), dtype=bool)] = 1.
        if float(pairwise.min()) < min_consistency:
            rejected.append(dict(photo='', reason='archived features disagree; fresh enrollment required'))
            return None, rejected
    vector = normalized_vector(np.mean([item[2] for item in accepted], axis=0))
    representative = accepted[len(accepted) // 2][1]
    return dict(vector=vector, landmarks=representative.landmarks, samples=len(accepted),
                templates=[item[2] for item in accepted],
                photos=[str(item[0]) for item in accepted]), rejected


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', type=Path, required=True, help='Exact existing database filename')
    parser.add_argument('--root', type=Path, default=PACKAGE_ROOT, help='Application root containing denseface.json and models')
    parser.add_argument('--apply', action='store_true', help='Back up, migrate and write the planned dense features')
    parser.add_argument('--schema-only', action='store_true', help='Only inspect/create the additive dense columns')
    parser.add_argument('--min-consistency', type=float, default=.35, help='Minimum pairwise cosine among archived photos')
    args = parser.parse_args(argv)
    if not 0 <= args.min_consistency < 1:
        parser.error('--min-consistency must be in [0,1)')
    store = DenseStore(args.db)
    application_root = args.root.expanduser().resolve()
    with store._connect(readonly=True) as connection:
        columns = {row[1] for row in connection.execute('PRAGMA table_info(owners)')}
        if not {'owner_id', 'name', 'embedding'}.issubset(columns):
            raise ValueError('not the original owners database; refusing to alter it')
        records = [dict(row) for row in connection.execute('SELECT * FROM owners ORDER BY owner_id')]
    if args.schema_only:
        missing = [name for name, _ in DENSE_COLUMNS if name not in columns]
        backup = store.migrate() if args.apply else None
        print(json.dumps(dict(database=str(store.path), dry_run=not args.apply, missing_columns=missing,
                              backup=str(backup) if backup else None), ensure_ascii=False, indent=2))
        return 0
    from denseface_upgrade.pipeline import Pipeline
    pipeline = Pipeline(application_root)
    try:
        return migrate_profiles(store, application_root, records, pipeline, args.apply, args.min_consistency)
    finally:
        close = getattr(pipeline, 'close', None)
        if close is not None:
            close()


def migrate_profiles(store, application_root, records, pipeline, apply=False, min_consistency=.35):
    """Plan first, then commit one feature batch without replacing legacy fields.

    Preparation can be slow, so check each legacy source again inside the write
    transaction. A concurrent re-enrollment invalidates this plan rather than
    letting old archive images overwrite newer identity data.
    """
    # A legacy centroid alone is usable for recognition, but not a completed
    # multi-template upgrade. Rebuild available photos when templates are absent
    # or fail integrity validation instead of marking that identity up to date.
    existing = {r['owner_id'] for r in store.profiles(pipeline.descriptor)
                if 'template_index' in r}
    plan = []; report = []
    for record in records:
        owner_id = record['owner_id']
        if owner_id in existing:
            report.append(dict(owner_id=owner_id, action='already_current'))
            continue
        photos = candidate_photos(store.path, record, application_root)
        if not photos:
            report.append(dict(owner_id=owner_id, action='needs_enrollment', reason='no archived enrollment photo'))
            continue
        prepared, rejected = prepare_profile(pipeline, photos, min_consistency)
        if prepared is None:
            report.append(dict(owner_id=owner_id, action='needs_enrollment', rejected=rejected))
            continue
        plan.append((record, prepared))
        report.append(dict(owner_id=owner_id, action='rebuild', samples=prepared['samples'],
                           photos=prepared['photos'], rejected=rejected,
                           recommendation='collect 3-5 fresh diverse frames' if prepared['samples'] < 3 else ''))
    backup = None
    if apply:
        backup = store.migrate()
        if plan and backup is None:
            backup = store.backup()
        with store._connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            for original, prepared in plan:
                owner_id = original['owner_id']
                current = connection.execute('SELECT * FROM owners WHERE owner_id=?', (owner_id,)).fetchone()
                if current is None or bytes(current['embedding']) != bytes(original['embedding']):
                    raise RuntimeError('identity changed during migration; retry after stopping enrollment: %s' % owner_id)
                if 'photo_path' in original and current['photo_path'] != original['photo_path']:
                    raise RuntimeError('enrollment photo changed during migration; retry: %s' % owner_id)
                store.save_dense(owner_id, prepared['vector'], pipeline.descriptor,
                                 prepared['landmarks'], prepared['samples'], db=connection,
                                 templates=prepared['templates'])
    print(json.dumps(dict(database=str(store.path), dry_run=not apply, descriptor=pipeline.descriptor,
                          rebuild_count=len(plan), backup=str(backup) if backup else None, owners=report),
                     ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        print('Migration stopped without deleting legacy records: %s' % exc, file=sys.stderr)
        raise SystemExit(1)
