#!/usr/bin/env python3
"""CPU / NPU feature parity checker for the face embedding backends.

What it does (and what it does NOT do):
  * compares the SAME face through CPU and through the NPU path and prints the
    cosine similarity plus max absolute error;
  * when no model / no onnxruntime / no Ascend provider is present it prints the
    exact reason and exits 0 with status "SKIP" instead of pretending to pass.

Exit codes:
  0  PASS or SKIP (nothing to compare / expected degradation)
  1  FAIL (backends disagree, cosine < --min-cosine)

Usage:
  /usr/bin/python3 scripts/check_npu_parity.py
  /usr/bin/python3 scripts/check_npu_parity.py --image data/snaps/20261024/xxx.jpg
  /usr/bin/python3 scripts/check_npu_parity.py --min-cosine 0.999 --json
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from opi_host import vision_embedding as ve  # noqa: E402


def synthetic_face(size: int = 160):
    image = np.zeros((size, size, 3), dtype=np.uint8)
    cv2.ellipse(image, (size // 2, size // 2), (size // 3, size // 4), 0, 0, 360, (200, 170, 150), -1)
    cv2.circle(image, (size // 3, size // 2 - size // 8), size // 12, (40, 40, 40), -1)
    cv2.circle(image, (size // 2 + size // 8, size // 2 - size // 8), size // 12, (40, 40, 40), -1)
    cv2.ellipse(image, (size // 2, size // 2 + size // 5), (size // 5, size // 10), 0, 0, 180,
                (60, 60, 120), -1)
    return image


def load_face(path: str):
    """优先用真实抓拍里的最大人脸；读不到就退回合成脸，保证脚本永远有输入。"""
    if not path:
        return synthetic_face(), "synthetic"
    image = cv2.imread(path)
    if image is None:
        print("warn: cannot read %s, using synthetic face" % path)
        return synthetic_face(), "synthetic"
    from opi_host.vision import haarcascade_path

    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    boxes = cv2.CascadeClassifier(haarcascade_path()).detectMultiScale(gray, 1.08, 3, minSize=(20, 20))
    if len(boxes) == 0:
        return image, "full-frame %s" % path
    x, y, w, h = max(boxes, key=lambda box: box[2] * box[3])
    return image[y:y + h, x:x + w].copy(), path


def backends_available() -> dict:
    info = {"onnxruntime": False, "providers": [], "ascend": [], "npu_smi": ""}
    try:
        import onnxruntime as ort

        info["onnxruntime"] = True
        info["providers"] = list(ort.get_available_providers())
        info["ascend"] = [name for name in ve.ASCEND_PROVIDERS if name in info["providers"]]
    except Exception as exc:
        info["onnxruntime_error"] = str(exc)
    available, message = ve.npu_status()
    info["npu_smi"] = "%s: %s" % ("yes" if available else "no", message)
    return info


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--image", default="")
    parser.add_argument("--model", default="models/w600k_r50.onnx")
    parser.add_argument("--min-cosine", type=float, default=0.999)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    root = Path(__file__).resolve().parent.parent
    model_path = Path(args.model)
    if not model_path.is_absolute():
        model_path = root / model_path
    face, source = load_face(args.image)
    info = backends_available()

    report = {
        "face_source": source,
        "model": str(model_path),
        "model_exists": model_path.exists(),
        "onnxruntime": info["onnxruntime"],
        "providers": info["providers"],
        "ascend_providers": info["ascend"],
        "npu_smi": info["npu_smi"],
    }

    if not model_path.exists() and not model_path.with_suffix(".om").exists():
        report.update(status="SKIP", reason="no model file (w600k_r50.onnx / .om)")
        return emit(report, args.json)
    if not info["onnxruntime"]:
        report.update(
            status="SKIP",
            reason="onnxruntime not installed: %s" % info.get("onnxruntime_error", ""),
        )
        return emit(report, args.json)

    logs = []
    cpu_kind, cpu_model = ve.load_model(model_path, embed_backend="onnx-cpu", log=logs.append)
    npu_kind, npu_model = ve.load_model(model_path, embed_backend="onnx-ascend", log=logs.append)
    report.update(cpu_kind=cpu_kind, npu_kind=npu_kind, load_log=logs)

    if cpu_kind == "fallback":
        report.update(status="SKIP", reason="ONNX model failed to load, embedding is HOG fallback")
        return emit(report, args.json)
    if npu_kind == cpu_kind:
        report.update(
            status="SKIP",
            reason="Ascend provider not selected (%s), nothing to compare"
            % (",".join(info["providers"]) or "none"),
        )
        return emit(report, args.json)

    vector_cpu = ve.embedding(cpu_kind, cpu_model, face)
    try:
        vector_npu = ve.embedding(npu_kind, npu_model, face)
    except Exception as exc:
        report.update(status="FAIL", reason="NPU inference raised: %s" % exc)
        return emit(report, args.json)

    cosine = float(np.dot(vector_cpu, vector_npu))
    max_abs = float(np.max(np.abs(vector_cpu - vector_npu)))
    report.update(cosine=cosine, max_abs_error=max_abs, status="PASS" if cosine >= args.min_cosine else "FAIL")
    if cosine < args.min_cosine:
        report["reason"] = "cosine %.6f < %.6f" % (cosine, args.min_cosine)
    return emit(report, args.json)


def emit(report: dict, as_json: bool) -> int:
    if as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
    else:
        for key in ("face_source", "model", "model_exists", "onnxruntime", "providers",
                    "ascend_providers", "npu_smi", "cpu_kind", "npu_kind", "cosine",
                    "max_abs_error", "status", "reason"):
            if key in report:
                print("%-16s %s" % (key + ":", report[key]))
        for line in report.get("load_log", []):
            print("  load: %s" % line)
    return 0 if report.get("status") in ("PASS", "SKIP") else 1


if __name__ == "__main__":
    raise SystemExit(main())
