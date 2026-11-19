#!/usr/bin/env python3
"""Re-embed owners whose descriptor no longer matches the current algorithm.

Why: HOG v2 -> v3 changed the feature space, so old rows are skipped by the
recognizer on purpose (comparing across versions would silently mis-match).
Most owners already have an enrollment photo archived at
data/snaps/<YYYYMMDD>/<time>_enroll_<owner_id>.jpg, so we can rebuild the
embedding from that single photo instead of asking the person to come back.

Dry-run by default. Add --apply to actually write.

Usage:
  /usr/bin/python3 scripts/migrate_embeddings.py                 # show plan
  /usr/bin/python3 scripts/migrate_embeddings.py --apply         # write 5-frame-equivalent
  /usr/bin/python3 scripts/migrate_embeddings.py --apply --db data/opi_host.db

Caveat: a single archived frame is weaker than a fresh 5-frame enrollment.
Owners rebuilt this way are re-embedded from 1 photo; re-enroll in person when
possible. The script prints exactly which owners it could not rebuild.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from opi_host import vision_embedding as ve  # noqa: E402
from opi_host.db import Store  # noqa: E402
from opi_host.vision import haarcascade_path  # noqa: E402


def find_photo(root: Path, owner_id: str):
    """在归档里找这个住户最近一张 *_enroll_<owner_id>.jpg。"""
    matches = sorted(root.glob("snaps/*/*_enroll_%s.jpg" % owner_id))
    if matches:
        return matches[-1]
    # 退一步：找这张脸最近的任何抓拍（owner 事件里的 snap_path 也可）
    return None


def crop_largest_face(image):
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    boxes = cv2.CascadeClassifier(haarcascade_path()).detectMultiScale(
        gray, 1.08, 3, minSize=(20, 20)
    )
    if len(boxes) == 0:
        return None
    x, y, w, h = max(boxes, key=lambda box: box[2] * box[3])
    return image[y:y + h, x:x + w].copy()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default="data/opi_host.db")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    root = Path(__file__).resolve().parent.parent
    db_path = Path(args.db)
    if not db_path.is_absolute():
        db_path = root / db_path
    if not db_path.exists():
        print("database not found: %s" % db_path)
        return 1
    store = Store(db_path.parent)
    target = ve.descriptor_for("fallback")

    print("current descriptor: %s" % target)
    rebuild, skipped = [], []
    for record in store.owner_records():
        owner_id, name = record["owner_id"], record["name"]
        descriptor = record.get("descriptor") or ""
        if descriptor == target:
            print("  OK       %-14s %s" % (owner_id, name))
            continue
        photo = find_photo(db_path.parent, owner_id)
        if photo is None:
            skipped.append((owner_id, name, "no archived enrollment photo"))
            continue
        image = cv2.imread(str(photo))
        face = crop_largest_face(image) if image is not None else None
        if face is None:
            skipped.append((owner_id, name, "no face in %s" % photo))
            continue
        rebuild.append((owner_id, name, descriptor, photo, face))

    for owner_id, name, descriptor, photo, _face in rebuild:
        print("  REBUILD  %-14s %s  (%s -> %s)  from %s"
              % (owner_id, name, descriptor or "?", target, photo.name))
    for owner_id, name, reason in skipped:
        print("  SKIP     %-14s %s  %s" % (owner_id, name, reason))

    if not args.apply:
        print("\ndry-run: %d to rebuild, %d skipped. re-run with --apply to write."
              % (len(rebuild), len(skipped)))
        return 0

    for owner_id, name, _descriptor, _photo, face in rebuild:
        vector = ve.embedding("fallback", None, face)
        store.save_owner(owner_id, name, vector, descriptor=target)
        print("  wrote    %s" % owner_id)
    print("done: %d owners re-embedded, %d still need an in-person re-enroll."
          % (len(rebuild), len(skipped)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
