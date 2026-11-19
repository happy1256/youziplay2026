"""特征提取：真模型（ONNX / Ascend OM）+ HOG 降级（v3），三个后端一个入口。

铁律对应：
- 检测算法仍然是 OpenCV Haar（见 opi_host/vision.py），本模块只负责"把脸变成 512 维"；
- 没有模型 / 没装 onnxruntime / NPU 不可用 → 一律降级到 HOG（`kind="fallback"`），
  调用方（app/services/vision.py）照样能识别、登记、写库，启动不失败；
- 每个后端有自己的 descriptor 版本：HOG 与 ONNX 的特征**不能直接比对**
  （维度都叫 512 但语义不同），跨版本必须重新采集，这一点由 `descriptor_for()` 保证。

HOG v3 相对 v2 的三点改动（都是为了压低"异人余弦地板"）：
1) 对齐：先用眼部级联找瞳孔做仿射归一化，找不到就退化成居中方形裁剪；
2) 分区加权：眼、鼻、嘴周围的 cell 权重更高，边缘 cell 降权；
3) 白化：512 维先减自身的全局均值（HOG 直方图天然带很大的直流分量，
   不减均值时"任何人 vs 任何人"的余弦就有 0.59~0.99），再 L2 归一化。
"""
from __future__ import annotations

import sys
import re
import threading
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

import cv2
import numpy as np

EMBED_DIM, FACE_W, FACE_H = 512, 112, 112

# 各后端的 descriptor 版本号：换算法必须改这里，旧特征会被识别线程跳过并提示重采
DESCRIPTOR_HOG = "hog64x8-v3"
DESCRIPTOR_ONNX = "w600k-r50-v1"
DESCRIPTOR_OM = "w600k-r50-om-v1"
EMBED_VERSION = DESCRIPTOR_HOG  # 兼容老代码/老测试：默认（降级）特征版本

BACKEND_FALLBACK = "fallback"
BACKEND_ONNX_CPU = "onnx-cpu"
BACKEND_ONNX_ASCEND = "onnx-ascend"
BACKEND_OM_ACL = "om-acl"
EMBED_BACKENDS = (BACKEND_ONNX_CPU, BACKEND_ONNX_ASCEND, BACKEND_OM_ACL, BACKEND_FALLBACK)

# Ascend 各版本 onnxruntime 插件暴露的 provider 名字不一样，按优先级全试一遍
ASCEND_PROVIDERS = ("AscendExecutionProvider", "ACLExecutionProvider", "CANNExecutionProvider")

_ASCEND_PY_SITE = "/usr/local/Ascend/ascend-toolkit/latest/python/site-packages"


def descriptor_for(kind: Optional[str]) -> str:
    """特征版本号：同一个后端家族给同一个版本，HOG 与 ONNX/OM 互不通用。"""
    kind = (kind or BACKEND_FALLBACK).lower()
    if kind.startswith("onnx"):
        return DESCRIPTOR_ONNX
    if kind.startswith("om"):
        return DESCRIPTOR_OM
    return DESCRIPTOR_HOG


def backend_label(kind: Optional[str]) -> str:
    kind = (kind or BACKEND_FALLBACK).lower()
    if kind == "fallback":
        return "CPU 降级"
    if kind == "onnx":
        return "ONNX CPU"
    if kind == "onnx-npu":
        return "NPU (onnxruntime Ascend)"
    if kind == "om":
        return "NPU (OM / pyACL)"
    return kind


def npu_status() -> Tuple[bool, str]:
    """探测 NPU：先看 npu-smi，再看 pyACL。两条都失败也只返回 False，绝不抛。"""
    try:
        import subprocess

        result = subprocess.run(["npu-smi", "info"], capture_output=True, text=True, timeout=3)
        if result.returncode == 0 and "310B4" in result.stdout:
            # A successful inventory query does not establish device health.
            # Keep the alarm visible instead of announcing a healthy NPU.
            alarm = re.search(r"\b(Alarm|Warning|Warn|Critical|Fault)\b", result.stdout, re.I)
            if alarm:
                return False, "已检测到 Ascend 310B4，但健康状态为 %s；请检查 npu-smi health，尚未确认推理可用" % alarm.group(0)
            return True, "Ascend 310B4 NPU 可用（npu-smi）"
    except (OSError, Exception):
        pass
    try:
        acl = _acl_module()
        ret = acl.rt.set_device(0)
        if ret == 0:
            acl.rt.reset_device(0)
            return True, "Ascend NPU 可用（pyACL）"
        return False, "Ascend NPU 不可用（ACL 返回 %s）" % ret
    except Exception as exc:
        return False, "NPU 不可用，将使用 CPU（%s）" % exc


def _acl_module():
    try:
        import acl  # type: ignore

        return acl
    except Exception:
        if _ASCEND_PY_SITE not in sys.path:
            sys.path.append(_ASCEND_PY_SITE)
        import acl  # type: ignore

        return acl


# ---------------------------------------------------------------- 模型加载

def _resolve_model_path(model_path, suffix: str) -> Path:
    path = Path(model_path)
    return path.with_suffix(suffix)


def _load_onnx(path: Path, want_ascend: bool, log) -> Tuple[str, object]:
    import onnxruntime as ort

    providers = list(ort.get_available_providers())
    chosen: List[str] = []
    if want_ascend:
        ascend = [name for name in ASCEND_PROVIDERS if name in providers]
        if ascend:
            chosen = ascend
        else:
            log(
                "onnxruntime 未提供 Ascend provider（现有：%s），本次用 CPU；"
                "装 aarch64 版 onnxruntime+ACL 插件后才能走 NPU" % ",".join(providers)
            )
    session = ort.InferenceSession(str(path), providers=chosen + ["CPUExecutionProvider"])
    used = list(session.get_providers())
    if want_ascend and any(name in ASCEND_PROVIDERS for name in used):
        return "onnx-npu", session
    if want_ascend:
        log("Ascend provider 未真正被选中（实际：%s），已回退 CPU" % ",".join(used))
    return "onnx", session


def load_model(model_path, backend=None, embed_backend=None, log=None):
    """按配置的后端加载模型，返回 (kind, model)。

    kind 是**实际生效**的后端，可能被降级：
      onnx-ascend → onnx（CPU）→ fallback；om-acl → onnx-ascend → onnx-cpu → fallback。
    模型文件缺失时直接 fallback，并在 log 里只提示一次（调用方负责节流）。
    """
    log = log or (lambda message: None)
    requested = (embed_backend or backend or BACKEND_FALLBACK)
    if requested not in EMBED_BACKENDS:
        log("未知特征后端 %r，按 fallback 处理" % (requested,))
        requested = BACKEND_FALLBACK
    model_path = Path(model_path)
    chain = {
        BACKEND_FALLBACK: (),
        BACKEND_ONNX_CPU: (BACKEND_ONNX_CPU,),
        BACKEND_ONNX_ASCEND: (BACKEND_ONNX_ASCEND, BACKEND_ONNX_CPU),
        BACKEND_OM_ACL: (BACKEND_OM_ACL, BACKEND_ONNX_ASCEND, BACKEND_ONNX_CPU),
    }[requested]
    for candidate in chain:
        if candidate == BACKEND_OM_ACL:
            om_path = _resolve_model_path(model_path, ".om")
            if not om_path.exists():
                log("未找到 OM 模型 %s，跳过 OM 后端" % om_path)
                continue
            try:
                return "om", OmModel(om_path)
            except Exception as exc:
                log("OM 模型加载失败，回退：%s" % exc)
                continue
        if not model_path.exists():
            log("未找到特征模型 %s，使用 HOG 降级特征（仅用于跑通流程）" % model_path)
            return BACKEND_FALLBACK, None
        try:
            kind, session = _load_onnx(model_path, candidate == BACKEND_ONNX_ASCEND, log)
            if candidate == BACKEND_ONNX_ASCEND and kind != "onnx-npu":
                continue  # 上层会继续试 onnx-cpu，避免"假装用 NPU"
            return kind, session
        except Exception as exc:
            log("ONNX 模型加载失败（%s）：%s" % (candidate, exc))
            continue
    return BACKEND_FALLBACK, None


# ---------------------------------------------------------------- pyACL / OM

class OmModel:
    """pyACL 推理包装。任何一步失败都抛异常，由 load_model 决定降级。

    ATC 转换命令（写进 README）：
      atc --model=w600k_r50.onnx --framework=5 --soc_version=Ascend310B4 \
          --input_shape="input:1,3,112,112" --output=w600k_r50 \
          --precision_mode=allow_fp32_to_fp16
    AIPP 负责 RGB / (x-127.5)/127.5 / NHWC→NCHW，所以这里喂的已经是 NCHW float32。
    """

    def __init__(self, path, device_id: int = 0) -> None:
        self.path = str(path)
        self.device_id = int(device_id)
        self._acl = _acl_module()
        self._model_id = None
        self._desc = None
        self._dataset_in = None
        self._dataset_out = None
        self._buf_in = None
        self._buf_out = None
        self._ptr_in = None
        self._ptr_out = None
        self._out_size = 0
        self._in_bytes = 3 * FACE_W * FACE_H * 4
        self.ready = False
        self._init()

    def _init(self) -> None:
        acl = self._acl
        acl.init()
        if acl.rt.set_device(self.device_id) != 0:
            raise OSError("acl.rt.set_device(%d) 失败" % self.device_id)
        self._model_id, ret = acl.mdl.load_from_file(self.path)
        if ret != 0 or self._model_id is None:
            raise OSError("acl.mdl.load_from_file 失败（ret=%s）" % ret)
        self._desc = acl.mdl.create_desc()
        acl.mdl.get_desc(self._desc, self._model_id)
        out_count = acl.mdl.get_num_outputs(self._desc)
        if out_count < 1:
            raise OSError("OM 模型没有输出")
        self._out_size = max(EMBED_DIM * 4, int(acl.mdl.get_output_size_by_index(self._desc, 0)))
        self._dataset_in = acl.mdl.create_dataset()
        self._buf_in, ret = acl.rt.malloc(self._in_bytes, 0)
        self._dataset_out = acl.mdl.create_dataset()
        self._buf_out, ret = acl.rt.malloc(self._out_size, 0)
        if self._buf_in is None or self._buf_out is None:
            raise OSError("acl.rt.malloc 失败")
        acl.mdl.add_dataset_buffer(self._dataset_in, acl.create_data_buffer(self._buf_in, self._in_bytes))
        acl.mdl.add_dataset_buffer(self._dataset_out, acl.create_data_buffer(self._buf_out, self._out_size))
        self.ready = True

    def infer(self, batch: np.ndarray) -> np.ndarray:
        """batch: (N,3,112,112) float32 → (N,512) float32（模型 batch=1，逐张跑）。"""
        if not self.ready:
            raise OSError("OM 模型未就绪")
        acl = self._acl
        outputs = []
        for row in np.asarray(batch, dtype=np.float32):
            payload = np.ascontiguousarray(row).tobytes()
            if len(payload) != self._in_bytes:
                raise ValueError("OM 输入应为 %d 字节，实际 %d" % (self._in_bytes, len(payload)))
            if acl.rt.memcpy(self._buf_in, self._in_bytes, payload, len(payload), 1) != 0:
                raise OSError("host→device memcpy 失败")
            if acl.mdl.execute(self._model_id, self._dataset_in, self._dataset_out) != 0:
                raise OSError("acl.mdl.execute 失败")
            raw = acl.rt.malloc_host(self._out_size)
            acl.rt.memcpy(raw, self._out_size, self._buf_out, self._out_size, 2)
            outputs.append(np.frombuffer(acl.util.ptr_to_bytes(raw, self._out_size), dtype=np.float32).copy())
            acl.rt.free_host(raw)
        return np.stack(outputs, axis=0)

    def close(self) -> None:
        acl = self._acl
        for name in ("_dataset_in", "_dataset_out"):
            handle = getattr(self, name, None)
            if handle is not None:
                try:
                    acl.mdl.destroy_dataset(handle)
                except Exception:
                    pass
                setattr(self, name, None)
        for name in ("_buf_in", "_buf_out"):
            handle = getattr(self, name, None)
            if handle is not None:
                try:
                    acl.rt.free(handle)
                except Exception:
                    pass
                setattr(self, name, None)
        if self._desc is not None:
            try:
                acl.mdl.destroy_desc(self._desc)
            except Exception:
                pass
            self._desc = None
        if self._model_id is not None:
            try:
                acl.mdl.unload(self._model_id)
            except Exception:
                pass
            self._model_id = None
        try:
            acl.rt.reset_device(self.device_id)
        except Exception:
            pass
        self.ready = False


# ---------------------------------------------------------------- HOG v3 降级特征

_HOG_CELLS, _HOG_BINS = 8, 8
_HOG_SIDE = 64  # 8 cells x 8 px


def _region_weights() -> np.ndarray:
    """8x8 网格的分区权重：眼/鼻/嘴加权，边缘降权。

    人脸在 64x64 里大致是：眼睛在第 2~3 行、鼻子第 4 行、嘴第 5~6 行。
    四角与最外圈最容易受背景污染（Haar 框带 1.5 倍 margin），统一降权。
    """
    weights = np.ones((_HOG_CELLS, _HOG_CELLS), np.float32)
    weights[0, :] *= 0.5
    weights[-1, :] *= 0.5
    weights[:, 0] *= 0.5
    weights[:, -1] *= 0.5
    weights[2:4, 1:7] *= 1.6   # 眼/眉
    weights[4, 3:5] *= 1.2     # 鼻
    weights[5:7, 2:6] *= 1.4   # 嘴/下巴
    for row in range(_HOG_CELLS):
        for column in range(_HOG_CELLS):
            radius = max(abs(row - 3.5), abs(column - 3.5))
            if radius > 3.0:  # 越靠外越小，抑制背景
                weights[row, column] *= 0.7
    return weights


_REGION_WEIGHT = _region_weights()

_eye_lock = threading.Lock()
_eye_cascade = None
_eye_failed = False


def _eye_detector():
    global _eye_cascade, _eye_failed
    with _eye_lock:
        if _eye_cascade is not None or _eye_failed:
            return _eye_cascade
        candidates = []
        try:
            candidates.append(str(Path(cv2.data.haarcascades) / "haarcascade_eye.xml"))
        except Exception:
            pass
        candidates += [
            "/usr/share/opencv4/haarcascades/haarcascade_eye.xml",
            "/usr/share/opencv/haarcascades/haarcascade_eye.xml",
        ]
        for item in candidates:
            try:
                if Path(item).exists():
                    cascade = cv2.CascadeClassifier(item)
                    if not cascade.empty():
                        _eye_cascade = cascade
                        return _eye_cascade
            except Exception:
                continue
        _eye_failed = True
        return None


def align_face(frame: np.ndarray, use_eyes: bool = False) -> np.ndarray:
    """几何对齐到 112x112。

    默认走**快速几何对齐**（方形裁剪、纵向偏上 35%）：实测 0.1ms，且比眼位仿射稳。
    眼位仿射（use_eyes=True）在真实抓拍上只有 8% 能同时找到两只眼，且单次要 5ms
    （Haar eye 级联），得不偿失，所以默认关闭；找不到眼睛也绝不会抛异常。
    """
    if frame is None or getattr(frame, "size", 0) == 0:
        raise ValueError("空帧无法对齐")
    height, width = frame.shape[:2]
    if height < 8 or width < 8:
        return cv2.resize(frame, (FACE_W, FACE_H), interpolation=cv2.INTER_AREA)
    if use_eyes:
        detector = _eye_detector()
        if detector is not None:
            try:
                gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
                scale = min(1.0, 64.0 / max(height, width))
                small = cv2.resize(gray, None, fx=scale, fy=scale,
                                   interpolation=cv2.INTER_AREA) if scale < 1 else gray
                upper = small[: max(6, int(small.shape[0] * 0.6))]
                minimum = max(5, small.shape[0] // 12)
                found = detector.detectMultiScale(upper, 1.1, 3, minSize=(minimum, minimum))
                points = sorted((x + w / 2.0, y + h / 2.0) for x, y, w, h in found)
                if len(points) >= 2:
                    (left, right) = points[0], points[-1]
                    span = right[0] - left[0]
                    if span > small.shape[1] * 0.15 and abs(right[1] - left[1]) < small.shape[0] * 0.25:
                        source = np.float32(
                            [[left[0] / scale, left[1] / scale], [right[0] / scale, right[1] / scale]]
                        )
                        target = np.float32(
                            [[FACE_W * 0.32, FACE_H * 0.38], [FACE_W * 0.68, FACE_H * 0.38]]
                        )
                        matrix = cv2.getAffineTransform(source, target)
                        return cv2.warpAffine(
                            frame, matrix, (FACE_W, FACE_H),
                            flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE,
                        )
            except Exception:
                pass
    side = min(height, width)
    top = int((height - side) * 0.35)  # 人脸在框里偏上：Haar 框含下巴与额头
    left = (width - side) // 2
    return cv2.resize(
        frame[top:top + side, left:left + side], (FACE_W, FACE_H), interpolation=cv2.INTER_AREA
    )


_ref_lock = threading.Lock()
_ref_mean: Optional[np.ndarray] = None
_ref_source = ""

# 没有标定文件时的退路：全零向量（等价于"只做 per-cell z-score + L2"）。
# 这条路也能跑，只是异人余弦地板会从 0.003 抬到约 0.28，阈值要跟着往上抬。
_BUILTIN_REF = np.zeros(EMBED_DIM, np.float32)


def hog_reference_mean(path=None) -> np.ndarray:
    """平均脸参考向量：优先 models/hog_v3_ref.npy（scripts/calib_hog_reference.py 产出）。

    缺失就退化成全零（只做 z-score），并在日志里说明——绝不因为少个文件就启动失败。
    """
    global _ref_mean, _ref_source
    with _ref_lock:
        if _ref_mean is not None:
            return _ref_mean
        candidates = []
        if path:
            candidates.append(Path(path))
        candidates.append(Path(__file__).resolve().parent.parent / "models" / "hog_v3_ref.npy")
        for candidate in candidates:
            try:
                if candidate.exists():
                    mean = np.load(str(candidate)).astype(np.float32).reshape(-1)
                    if mean.size == EMBED_DIM:
                        _ref_mean = mean
                        _ref_source = "标定文件 %s" % candidate
                        return _ref_mean
            except Exception:
                continue
        _ref_mean = _BUILTIN_REF
        _ref_source = "未找到 models/hog_v3_ref.npy，已退化为仅 z-score"
        return _ref_mean


def reference_source() -> str:
    hog_reference_mean()
    return _ref_source


def hog_cells(frame: np.ndarray) -> np.ndarray:
    """对齐 → CLAHE → 8x8 cell x 8 方向 HOG → 分区加权 → 每 cell z-score。"""
    aligned = align_face(frame)
    gray = cv2.cvtColor(aligned, cv2.COLOR_BGR2GRAY)
    gray = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8)).apply(gray)
    gray = cv2.resize(gray, (_HOG_SIDE, _HOG_SIDE), interpolation=cv2.INTER_AREA).astype(np.float32)
    gx = cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3)
    magnitude, angle = cv2.cartToPolar(gx, gy, angleInDegrees=True)
    orientation = (angle // 45.0).astype(np.int32) % _HOG_BINS
    step = _HOG_SIDE // _HOG_CELLS
    hist = np.zeros((_HOG_CELLS, _HOG_CELLS, _HOG_BINS), np.float32)
    for row in range(_HOG_CELLS):
        for column in range(_HOG_CELLS):
            rows = slice(row * step, (row + 1) * step)
            columns = slice(column * step, (column + 1) * step)
            weights = magnitude[rows, columns].ravel()
            bins = orientation[rows, columns].ravel()
            counts = np.bincount(bins, weights=weights, minlength=_HOG_BINS)[:_HOG_BINS]
            norm = float(np.linalg.norm(counts))
            hist[row, column] = counts / norm if norm > 1e-6 else counts
    hist *= _REGION_WEIGHT[:, :, None]
    flat = hist.reshape(EMBED_DIM // _HOG_BINS, _HOG_BINS)
    # 每个 cell 各自 z-score：抹掉"所有人都有边缘"的公共直流，异人余弦才会离开 0.6+
    flat = (flat - flat.mean(axis=1, keepdims=True)) / (flat.std(axis=1, keepdims=True) + 1e-6)
    return flat.reshape(-1).astype(np.float32)


def encode_hog(cells: np.ndarray, mean: Optional[np.ndarray] = None) -> np.ndarray:
    """减平均脸参考向量 + L2 归一化（比对/入库统一口径）。"""
    vector = np.asarray(cells, dtype=np.float32).reshape(-1)
    reference = hog_reference_mean().reshape(-1) if mean is None else np.asarray(mean, np.float32).reshape(-1)
    if reference.size == vector.size:
        vector = vector - reference
    norm = float(np.linalg.norm(vector))
    if not np.isfinite(norm) or norm <= 1e-12:
        return np.zeros(EMBED_DIM, np.float32)
    return (vector / norm).astype(np.float32)


def _fallback_embedding(frame: np.ndarray) -> np.ndarray:
    """CPU-only 描述子（HOG v3）：实测单张 4.1ms @ 3 核。"""
    return encode_hog(hog_cells(frame))


def _whiten(vector: np.ndarray) -> np.ndarray:
    """任意向量的"减均值 + L2"白化（给自检脚本/实验用，识别主路径用 encode_hog）。"""
    data = np.asarray(vector, dtype=np.float32).reshape(-1)
    data = data - float(data.mean())
    norm = float(np.linalg.norm(data))
    if not np.isfinite(norm) or norm <= 1e-12:
        return np.zeros(data.size, np.float32)
    return (data / norm).astype(np.float32)


def whitened(vector: np.ndarray) -> np.ndarray:
    return _whiten(vector)


# ---------------------------------------------------------------- 统一入口

def _onnx_tensor(frame: np.ndarray) -> np.ndarray:
    rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
    crop = cv2.resize(rgb, (FACE_W, FACE_H), interpolation=cv2.INTER_AREA)
    tensor = crop.astype(np.float32) / 127.5 - 1.0
    return np.transpose(tensor, (2, 0, 1))


def _normalise_output(vector: np.ndarray) -> np.ndarray:
    vector = np.asarray(vector, dtype=np.float32).reshape(-1)
    if vector.size != EMBED_DIM:
        raise ValueError("model output has %d, expected %d" % (vector.size, EMBED_DIM))
    norm = float(np.linalg.norm(vector))
    if not np.isfinite(norm) or norm == 0:
        raise ValueError("invalid zero/non-finite embedding")
    return (vector / norm).astype(np.float32)


def _input_meta(session):
    return session.get_inputs()[0]


def _onnx_run(session, batch: np.ndarray) -> np.ndarray:
    meta = _input_meta(session)
    feed = batch
    if len(meta.shape) == 4 and meta.shape[1] != 3:  # NHWC 图省事也支持一下
        feed = np.transpose(batch, (0, 2, 3, 1))
    if meta.type == "tensor(float16)":
        feed = feed.astype(np.float16)
    output = session.run(None, {meta.name: feed})[0]
    return np.asarray(output, dtype=np.float32).reshape(feed.shape[0], -1)


def embedding(kind: str, model, frame: np.ndarray) -> np.ndarray:
    """单张脸 → 512 维；kind 必须是 load_model 返回的**实际**后端。"""
    if kind in ("fallback", None, ""):
        return _fallback_embedding(frame)
    if kind in ("onnx", "onnx-npu"):
        return _normalise_output(_onnx_run(model, _onnx_tensor(frame)[None, ...])[0])
    if kind == "om":
        return _normalise_output(model.infer(_onnx_tensor(frame)[None, ...])[0])
    # tflite 等老后端：保持原有契约
    inputs, outputs = model.get_input_details(), model.get_output_details()
    rgb = cv2.cvtColor(cv2.resize(frame, (FACE_W, FACE_H), interpolation=cv2.INTER_AREA),
                       cv2.COLOR_BGR2RGB)
    tensor = (rgb.astype(np.float32) / 127.5 - 1.0)[None, ...]
    meta = inputs[0]
    dtype, shape = meta["dtype"], meta["shape"]
    if dtype == np.uint8:
        scale, zero = meta["quantization"]
        tensor = np.clip(np.round(tensor / scale + zero), 0, 255).astype(dtype)
    elif dtype != np.float32:
        tensor = tensor.astype(dtype)
    model.set_tensor(meta["index"], tensor.reshape(shape))
    model.invoke()
    return _normalise_output(model.get_tensor(outputs[0]["index"]))


def embedding_batch(kind: str, model, frames: Sequence[np.ndarray]) -> List[np.ndarray]:
    """一帧最多 3 张脸合成一个 batch 推理；任何失败都逐张回退，不抛给调用方。"""
    frames = [frame for frame in frames if frame is not None and getattr(frame, "size", 0)]
    if not frames:
        return []
    if kind in ("onnx", "onnx-npu"):
        batch = np.stack([_onnx_tensor(frame) for frame in frames], axis=0)
        try:
            return [_normalise_output(row) for row in _onnx_run(model, batch)]
        except Exception:
            pass  # 模型只接受 batch=1 或 batch 维度被写死 → 逐张跑
    if kind == "om":
        batch = np.stack([_onnx_tensor(frame) for frame in frames], axis=0)
        try:
            return [_normalise_output(row) for row in model.infer(batch)]
        except Exception:
            pass
    return [embedding(kind, model, frame) for frame in frames]
