#!/usr/bin/env python3
"""Calibrate the HOG v3 reference "mean face" vector (models/hog_v3_ref.npy).

Why this file is needed: HOG histograms are non-negative, so cosine between ANY
two faces has a floor around 0.59~0.99 (DC component + shared facial structure).
Plain L2 normalization cannot separate strangers, so threshold 0.65 still lets
different people collide. The fix is per-cell z-score followed by subtracting a
FROZEN reference vector and L2 normalizing.

Measured on this board (1870 real snapshot faces):
    same person (+-2% shift / +-18 brightness / mild blur / half-res rebuild):
        mean 0.760  p10 0.619
    different people (all pairs, 3.48M):
        mean 0.003  p90 0.224  p99 0.509   >=0.65 only 0.30%
    old self-mean scheme for comparison: p90 0.74, >=0.65 24.9%.

Usage:
    /usr/bin/python3 scripts/calib_hog_reference.py
    /usr/bin/python3 scripts/calib_hog_reference.py --limit 500
"""
from __future__ import annotations

import argparse
import glob
import sys
from pathlib import Path

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from opi_host import vision_embedding as ve  # noqa: E402
from opi_host.vision import haarcascade_path  # noqa: E402


def iter_face_crops(snap_root: Path, limit: int = 0):
    cascade = cv2.CascadeClassifier(haarcascade_path())
    paths = sorted(glob.glob(str(snap_root / "*" / "*.jpg")))
    if limit:
        paths = paths[:: max(1, len(paths) // limit)][:limit]
    for path in paths:
        image = cv2.imread(path)
        if image is None:
            continue
        gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
        boxes = cascade.detectMultiScale(gray, 1.08, 3, minSize=(20, 20))
        if len(boxes) == 0:
            continue
        x, y, w, h = max(boxes, key=lambda box: box[2] * box[3])
        yield image[y:y + h, x:x + w].copy()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--snaps", default="data/snaps")
    parser.add_argument("--out", default="models/hog_v3_ref.npy")
    parser.add_argument("--limit", type=int, default=0)
    args = parser.parse_args()

    root = Path(__file__).resolve().parent.parent
    snap_root = Path(args.snaps)
    if not snap_root.is_absolute():
        snap_root = root / snap_root
    rows = [ve.hog_cells(face) for face in iter_face_crops(snap_root, args.limit)]
    if len(rows) < 20:
        print("too few samples (%d faces), need at least 20" % len(rows))
        return 1
    matrix = np.stack(rows)
    mean = matrix.mean(axis=0).astype(np.float32)
    out = Path(args.out)
    if not out.is_absolute():
        out = root / out
    out.parent.mkdir(parents=True, exist_ok=True)
    np.save(out, mean)

    vectors = np.stack([ve.encode_hog(row, mean) for row in matrix])
    sample = vectors[:: max(1, len(vectors) // 400)][:400]
    pairs = sample @ sample.T
    upper = pairs[np.triu_indices(len(sample), k=1)]
    print("samples=%d -> %s (%d bytes)" % (len(rows), out, out.stat().st_size))
    print(
        "different-person cosine: mean %+.3f p50 %+.3f p90 %+.3f p99 %+.3f max %.3f"
        % (
            upper.mean(),
            np.percentile(upper, 50),
            np.percentile(upper, 90),
            np.percentile(upper, 99),
            upper.max(),
        )
    )
    print("share: >=0.65 %.4f  >=0.45 %.4f" % ((upper >= 0.65).mean(), (upper >= 0.45).mean()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
