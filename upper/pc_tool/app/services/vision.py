"""视觉服务：模型加载、后台检测线程、居民识别、检测结果发布。

解决的现象：
1) 人脸检测只发生在跟踪线程里，界面拿不到结果 → 识别时预览上永远没有方框；
   现在由一个后台检测线程统一跑（默认 8Hz），结果发布给界面与跟踪线程共用，
   避免同一帧被 Haar 跑两遍（实测 640 宽 86.9ms/帧，320 宽 22.5ms/帧）。
2) 新版 app/services 里没有"识别居民"，框上不可能有姓名；现在补上：
   人脸裁剪 → 512 维特征 → 与住户特征做余弦比对 → 命中给姓名/相似度。
3) 启动时同步跑 npu-smi 会白屏、CascadeClassifier 多线程调用不安全，
   仍然保持"加载在后台线程 + 检测串行化"。
"""
from __future__ import annotations

import threading
import time
import hashlib
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from copy import copy
from typing import Callable, List, Optional, Sequence, Tuple

from core.config import VisionConfig
from core.scheduling import set_current_thread_nice
from app.services.strangers import PendingClusters, cluster_existing, position_key

try:  # 没装 OpenCV 时也要能进设置页
    import cv2  # type: ignore
except Exception:  # pragma: no cover
    cv2 = None  # type: ignore

try:
    import numpy as np
except Exception:  # pragma: no cover
    np = None  # type: ignore


def embedding_batch(kind, model, faces):
    """延迟导入：没装 cv2/numpy 时本模块仍要能被设置页 import。"""
    from opi_host.vision_embedding import embedding_batch as _batched

    return _batched(kind, model, faces)

try:
    from PIL import Image, ImageDraw, ImageFont
except Exception:  # pragma: no cover
    Image = None
    ImageDraw = None
    ImageFont = None

CJK_FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/truetype/arphic/uming.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
)


@dataclass
class FaceEntry:
    """一条检测结果：坐标 + 识别信息（发布给界面和跟踪线程）。"""

    box: Tuple[int, int, int, int]
    quality: float = 0.0
    name: str = ""
    owner_id: str = ""
    score: float = 0.0
    is_owner: bool = False
    recognized: bool = False
    # 第一名与第二名的分差：界面可据此提示"差一点就认错"
    margin: float = 0.0
    # 最后一轮识别用的 512 维特征（陌生人聚类、时序平滑共用）
    vector: object = None
    # 归属的陌生人档案（同一人多次出现共用一个 id）
    stranger_id: str = ""
    stranger_hits: int = 0
    geometry_id: int = 0
    first_seen: float = 0.0
    is_primary: bool = False


def _cjk_font(size: int):
    if ImageFont is None:
        return None
    for candidate in CJK_FONT_CANDIDATES:
        try:
            if Path(candidate).exists():
                return ImageFont.truetype(candidate, size)
        except Exception:
            continue
    return None


_TEXT_CACHE = {}
_TEXT_LOCK = threading.Lock()


def _text_tile(text: str, color, size: int):
    """把一段中文预渲染成 RGBA 小图并缓存。

    实测：每帧整图转 PIL 画字要 21.6ms（等于把预览又拖回卡死的老路），
    改成"小图缓存 + numpy alpha 混合"后约 0.1ms。
    """
    key = (text, color, size)
    with _TEXT_LOCK:
        tile = _TEXT_CACHE.get(key)
    if tile is not None:
        return tile
    font = _cjk_font(size)
    if font is None or Image is None or ImageDraw is None:
        return None
    try:
        probe = ImageDraw.Draw(Image.new("RGBA", (1, 1)))
        left, top, right, bottom = probe.textbbox((0, 0), text, font=font)
        width = max(1, right - left + 4)
        height = max(1, bottom - top + 4)
        canvas = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        ImageDraw.Draw(canvas).text(
            (2 - left, 2 - top), text, font=font, fill=(int(color[2]), int(color[1]), int(color[0]), 255)
        )
        tile = np.asarray(canvas)
    except Exception:
        return None
    with _TEXT_LOCK:
        if len(_TEXT_CACHE) > 256:
            _TEXT_CACHE.clear()
        _TEXT_CACHE[key] = tile
    return tile


def _blit_tile(image, tile, x: int, y: int) -> None:
    height, width = image.shape[:2]
    tile_h, tile_w = tile.shape[:2]
    x = max(0, min(max(0, width - 1), int(x)))
    y = max(0, min(max(0, height - 1), int(y)))
    x2 = min(width, x + tile_w)
    y2 = min(height, y + tile_h)
    if x2 <= x or y2 <= y:
        return
    part = tile[: y2 - y, : x2 - x]
    alpha = part[:, :, 3:4].astype(np.float32) / 255.0
    if not alpha.any():
        return
    region = image[y:y2, x:x2].astype(np.float32)
    blended = region * (1.0 - alpha) + part[:, :, :3][:, :, ::-1].astype(np.float32) * alpha
    image[y:y2, x:x2] = blended.astype(np.uint8)


def draw_detections(image, entries: Sequence[FaceEntry], show_names: bool = True, only_largest: bool = False):
    """在**已经缩放好**的画面上画人脸框（坐标就是图像坐标）。

    返回传入的同一个数组对象，尺寸不变（tests/test_vision_overlay.py 会断言）。
    颜色：已登记居民=绿，陌生人/未命中=橙，尚未识别=灰。
    """
    if not entries or cv2 is None:
        return image
    height, width = image.shape[:2]
    items = sorted(entries, key=lambda entry: entry.box[2] * entry.box[3], reverse=True)
    if only_largest:
        items = items[:1]
    items.sort(key=lambda entry:not getattr(entry,'is_primary',False))
    thickness = max(2, width // 320)
    labels = []
    for index, entry in enumerate(items):
        x, y, w, h = [int(v) for v in entry.box]
        x = max(0, min(max(0, width - 1), x))
        y = max(0, min(max(0, height - 1), y))
        w = max(1, min(width - x, w))
        h = max(1, min(height - y, h))
        if entry.is_owner:
            color = (60, 180, 60)
        elif entry.recognized:
            color = (0, 165, 255)
        else:
            color = (170, 170, 170)
        cv2.rectangle(image, (x, y), (x + w, y + h), color, thickness + (1 if index == 0 else 0))
        if show_names:
            # 相似度只保留 1 位小数：中文标签走"预渲染小图缓存"，字符串种类越少命中率越高
            if entry.is_owner:
                text = "%s %.1f" % (entry.name or entry.owner_id, entry.score)
            elif entry.recognized:
                text = "陌生人 %.1f" % entry.score
            else:
                text = getattr(entry, "status_text", "检测中")
            labels.append((x, y, text, color))
    if not labels:
        return image
    font_size = max(12, width // 42)
    scale = max(0.4, width / 1280.0)
    for x, y, text, color in labels:
        if text.isascii():
            cv2.putText(image, text, (x + 2, max(12, y - 6)), cv2.FONT_HERSHEY_SIMPLEX,
                        scale, color, max(1, thickness // 2), cv2.LINE_AA)
            continue
        tile = _text_tile(text, color, font_size)
        if tile is not None:
            _blit_tile(image, tile, x + 2, y - (font_size + 4))
            continue
        fallback = text.encode("ascii", "ignore").decode("ascii") or "..."
        cv2.putText(image, fallback, (x + 2, max(12, y - 6)), cv2.FONT_HERSHEY_SIMPLEX,
                    scale, color, max(1, thickness // 2), cv2.LINE_AA)
    return image


class VisionService:
    def __init__(self, cfg: VisionConfig, root: Path, on_state=None) -> None:
        self.cfg = cfg
        self.root = Path(root)
        self._on_state = on_state or (lambda message: None)
        self.model_kind: Optional[str] = None
        self.model = None
        self.descriptor: str = ""
        self.backend_text: str = "未加载"
        self.load_error = ""
        self.npu_available = False
        self.npu_used = False
        self.npu_message = "未检测"
        self.ready = False
        self.detector_error = ""
        self._detector = None
        self._lock = threading.RLock()
        self._thread: Optional[threading.Thread] = None

        # ---- 检测结果发布（界面/跟踪线程共用） ----
        self._entries: List[FaceEntry] = []
        self._published_at = 0.0
        self._entry_lock = threading.Lock()
        self._source_shape = (0, 0)
        self._source_at = 0.0
        self._tracking_entries = []
        self._tracking_at = 0.0
        self._tracking_seq = 0
        self._tracking_shape = (0,0)
        self._tracking_frame = None
        self._tracking_capture_id = None
        self._tracking_detected_at = None
        self._tracking_published_at = None
        self._identity_cache = {}
        from app.services.face_tracks import FaceTracks
        self._face_tracks = FaceTracks(max_age=1.0)
        self._landmark_samples = ()
        self._landmark_source_at = 0.0
        self._landmark_frame_id = None
        self._landmark_shape = (0,0)
        self._analyzer: Optional[threading.Thread] = None
        self._analyzer_stop = threading.Event()
        self._identity_thread: Optional[threading.Thread] = None
        self._identity_stop = threading.Event()
        self._identity_event = threading.Event()
        self._identity_lock = threading.Lock()
        self._identity_pending = None
        self.identity_dropped = 0
        self.last_identity_ms = 0.0
        self._camera = None
        self._owner_source = None
        self.last_detect_ms = 0.0
        self.detect_fps = 0.0
        self.analyzed_frames = 0
        self._recognition_at = 0.0
        self._profile_tick = 0
        self._stale_notice = False
        self.last_face_count = 0
        # 识别历史：由 app 注入的记录器（写库 + 存采集照）
        self._event_sink = None
        self._event_seen = {}
        # 陌生人：已建档特征源 + 未确认暂存区（连续 N 帧稳定才建档）
        self._stranger_source = None
        self._local_strangers: List[dict] = []
        self._stranger_lock = threading.Lock()
        # 批量取特征（默认 opi_host.vision_embedding.embedding_batch；测试可注入替身）
        self._embed_batch = embedding_batch
        self._pending = PendingClusters(
            getattr(cfg, "stranger_cluster_frames", 3),
            getattr(cfg, "stranger_threshold", 0.60),
        )
        self._stranger_seq = 0
        # (box, vector) 历史，用于时序平滑
        self._vector_history = deque(maxlen=max(1, cfg.smooth_frames))
        self.last_embed_ms = 0.0
        self.embed_backend = cfg.embed_backend

    # ---------- 启动 ----------
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._load, name="vision-load", daemon=True)
        self._thread.start()

    def _load(self) -> None:
        # DENSEFACE_V1: explicit opt-in; model errors remain visible, never pretend HOG is deep recognition.
        from denseface_upgrade.integration import bootstrap
        if bootstrap(self): return
        from opi_host import vision_embedding as ve

        if self.cfg.probe_npu:
            try:
                self.npu_available, self.npu_message = ve.npu_status()
            except Exception as exc:
                self.npu_message = "NPU 探测失败：%s" % exc
        else:
            self.npu_message = "已按配置跳过 NPU 探测"
        model_path = self.cfg.model_path
        path = Path(model_path)
        if not path.is_absolute():
            path = self.root / path
        reference = Path(self.cfg.hog_reference_path)
        if not reference.is_absolute():
            reference = self.root / reference
        try:
            ve.hog_reference_mean(reference)
        except Exception:
            pass
        try:
            self.model_kind, self.model = ve.load_model(
                path, embed_backend=self.cfg.embed_backend, log=self._notify
            )
            if self.model_kind == "fallback":
                self.load_error = "未找到可用特征模型（%s），已用 CPU 降级特征 HOG v3" % path
            else:
                self.load_error = ""
            # OM/pyACL is also an NPU backend. Report the loaded backend
            # independently of the health probe (which can report an alarm).
            self.npu_used = bool(self.model is not None and self.model_kind in ("om", "onnx-npu"))
            self.embed_backend = self.cfg.embed_backend
            self.descriptor = ve.descriptor_for(self.model_kind)
            self.backend_text = ve.backend_label(self.model_kind)
        except Exception as exc:
            self.model_kind = "fallback"
            self.model = None
            self.descriptor = ve.descriptor_for("fallback")
            self.backend_text = ve.backend_label("fallback")
            self.load_error = "模型加载失败，已降级：%s" % exc
        self.ready = True
        self._notify(
            "特征后端 %s（%s）｜%s｜参考向量：%s"
            % (self.backend_text, self.descriptor, self.npu_message, ve.reference_source())
        )

    def _notify(self, message: str) -> None:
        try:
            self._on_state(message)
        except Exception:
            pass

    # ---------- 检测器 ----------
    def detector(self):
        with self._lock:
            if self._detector is None:
                from opi_host.vision import MultiDetector

                try:
                    self._detector = MultiDetector(
                        self.cfg.detection_width,
                        self.cfg.face_margin,
                        min_face_size=self.cfg.min_face_size,
                        min_neighbors=self.cfg.min_neighbors,
                        scale_factor=self.cfg.scale_factor,
                        max_faces=self.cfg.max_faces,
                        profile_scan=self.cfg.profile_scan,
                        profile_min_neighbors=self.cfg.profile_min_neighbors,
                        profile_scale_factor=self.cfg.profile_scale_factor,
                        profile_min_face_size=self.cfg.profile_min_face_size,
                        nms_threshold=self.cfg.nms_threshold,
                        profile_clahe=self.cfg.profile_clahe,
                        profile_tracker=self.cfg.profile_tracker,
                        profile_tracker_frames=self.cfg.profile_tracker_frames,
                        profile_width=self.cfg.profile_width,
                        profile_interval=self.cfg.profile_interval,
                        frontal_roi=self.cfg.frontal_roi,
                        frontal_roi_pad=self.cfg.frontal_roi_pad,
                        frontal_full_interval=self.cfg.frontal_full_interval,
                        frontal_lost_frames=self.cfg.frontal_lost_frames,
                        rotation_scan=self.cfg.rotation_scan,
                        rotation_width=self.cfg.rotation_width,
                        rotation_budget_ms=self.cfg.rotation_budget_ms,
                    )
                except Exception as exc:
                    # 典型场景：apt 版 opencv 只有裸 .so，没有 cv2.data，级联文件定位失败
                    self.detector_error = str(exc)
                    self._notify("人脸检测不可用：%s" % exc)
                    raise RuntimeError(self.detector_error)
            return self._detector

    def detect(self, frame, want_profile: bool = True) -> List[object]:
        if getattr(self, '_dense', None) is not None:
            try: return self._dense.detect(frame)
            except Exception as exc:
                self.detector_error = str(exc)
                self._notify('稠密人脸检测失败：'+str(exc)); return []
        if frame is None or cv2 is None:
            return []
        try:
            with self._lock:  # Haar 检测器不可并发调用
                return self.detector().detect(frame, want_profile=want_profile)
        except Exception as exc:
            # 不再每帧抛异常刷屏：只提示一次，其余返回空列表
            if self.detector_error != str(exc):
                self.detector_error = str(exc)
                self._notify("人脸检测不可用：%s" % exc)
            return []

    def embed(self, face):
        if getattr(self, '_dense', None) is not None:
            samples = self._dense.pipeline.extract(face)
            if len(samples)!=1 or not samples[0].quality.ok: raise ValueError('需要一张清晰的单人人脸')
            return samples[0].vector
        from opi_host.vision_embedding import embedding

        if not self.ready:
            raise RuntimeError("模型仍在加载")
        started = time.monotonic()
        result = embedding(self.model_kind or "fallback", self.model, face)
        self.last_embed_ms = (time.monotonic() - started) * 1000.0
        return result

    # ---------- 后台检测线程 ----------
    def start_analyzer(self, camera, owner_source=None) -> bool:
        """启动检测线程：抓最新帧 → 检测 → 识别 → 发布（默认 8Hz）。"""
        self._camera = camera
        self._owner_source = owner_source
        if cv2 is None or np is None:
            return False
        if self._analyzer and self._analyzer.is_alive():
            return True
        self._analyzer_stop.clear()
        self._identity_stop.clear()
        self._identity_thread = threading.Thread(
            target=self._identity_loop, name="vision-identity", daemon=True
        )
        self._identity_thread.start()
        self._analyzer = threading.Thread(target=self._analyze_loop, name="vision-analyze", daemon=True)
        self._analyzer.start()
        return True

    def stop_analyzer(self) -> None:
        self._analyzer_stop.set()
        if self._analyzer and self._analyzer.is_alive():
            self._analyzer.join(timeout=2.0)
        self._analyzer = None
        self._identity_stop.set()
        self._identity_event.set()
        if self._identity_thread and self._identity_thread.is_alive():
            self._identity_thread.join(timeout=2.0)
        self._identity_thread = None
        with self._identity_lock:
            self._identity_pending = None

    @property
    def analyzer_running(self) -> bool:
        return bool(self._analyzer and self._analyzer.is_alive())

    def _analyze_loop(self) -> None:
        set_current_thread_nice(3)
        period = 1.0 / max(1.0, float(self.cfg.detect_fps))
        last = 0.0
        while not self._analyzer_stop.is_set():
            started = time.monotonic()
            if not self.ready:
                self._analyzer_stop.wait(0.2)
                continue
            frame = None
            source_at = started
            if self._camera is not None:
                from denseface_upgrade.integration import latest_exposure
                frame, age, exposure_id = latest_exposure(self._camera)
                source_at = time.monotonic()-max(0.,age)
                if frame is None or age > 0.5:
                    frame = None
            if frame is None:
                # No exposure means no analysis result. A fresh timestamp here
                # would falsely report a healthy face-result age with no camera.
                self._publish_tracking([], (0,0), 0.0)
                self._publish_landmarks([], (0,0), 0.0, None)
                self._publish([], (0, 0))
                self._analyzer_stop.wait(min(period, 0.2))
                continue
            if getattr(self, '_dense', None) is not None:
                if self._dense.last_frame_id == exposure_id:
                    self._analyzer_stop.wait(min(period, .05)); continue
                self._dense.last_frame_id = exposure_id
                self._dense.current_frame_id = exposure_id
            # 侧脸级联贵（+37ms），隔帧跑一次；脸不够多时才值得跑
            self._profile_tick += 1
            want_profile = self.cfg.profile_scan and (self._profile_tick % 2 == 0)
            detections = self.detect(frame, want_profile=want_profile)
            now = time.monotonic()
            # 检测器自己已经按 max_faces 截断，这里再兜一刀：任何检测实现都不允许超过上限
            detections = detections[: max(1, int(self.cfg.max_faces))]
            self.last_face_count = len(detections)
            entries = [
                FaceEntry(box=tuple(int(v) for v in det.box), quality=float(det.quality))
                for det in detections
            ]
            entries=self._face_tracks.update(entries,source_at,frame.shape[:2])
            # Reorder samples together with their geometry, never with names.
            by_box={tuple(map(int,det.box)):det for det in detections}
            detections=[by_box[entry.box] for entry in entries]
            for entry,det in zip(entries,detections):
                det.geometry_id=entry.geometry_id
            primary=next((e for e in entries if e.is_primary),None)
            pipeline=getattr(getattr(self,'_dense',None),'pipeline',None)
            if pipeline is not None and hasattr(pipeline,'set_primary_box'):
                pipeline.set_primary_box(primary.box if primary else None,source_at)
            # Publish geometry immediately; identity matching must not delay
            # steering or make an old exposure appear newly captured.
            geometry = [copy(entry) for entry in entries]
            self._publish_tracking(geometry, frame.shape[:2], source_at,frame=frame,
                                   frame_id=exposure_id, detected_at=now)
            self._publish_landmarks(detections if getattr(self,'_dense',None) is not None else [],
                                    frame.shape[:2], source_at, exposure_id)
            self._offer_identity(frame, entries, detections, now, source_at,frame_id=exposure_id)
            cost_ms = (time.monotonic() - started) * 1000.0
            self.last_detect_ms = cost_ms
            self.analyzed_frames += 1
            if last:
                instant = 1.0 / max(1e-3, now - last)
                self.detect_fps = 0.8 * self.detect_fps + 0.2 * instant
            last = now
            remaining = period - (time.monotonic() - started)
            # Even an over-budget inference yields briefly; otherwise a slow
            # detector can run back-to-back forever and starve Tk/control.
            self._analyzer_stop.wait(remaining if remaining > 0 else 0.008)

    def _offer_identity(self, frame, entries, detections, now, source_at,frame_id=None) -> None:
        job = (frame, entries, detections, now, source_at, frame.shape[:2],
               source_at if frame_id is None else frame_id)
        with self._identity_lock:
            if self._identity_pending is not None:
                self.identity_dropped += 1
            self._identity_pending = job
        self._identity_event.set()

    def _identity_loop(self) -> None:
        set_current_thread_nice(5)
        while not self._identity_stop.is_set():
            if not self._identity_event.wait(0.2):
                continue
            with self._identity_lock:
                job = self._identity_pending
                self._identity_pending = None
                if job is None:
                    self._identity_event.clear()
                    continue
            frame, entries, detections, now, source_at, shape,frame_id = job
            started = time.monotonic()
            try:
                if getattr(self,'_dense',None) is not None:
                    self._dense.attach(self,entries,detections,now,frame_id=frame_id)
                else:self._attach_identities(entries, detections, now)
                self._publish(entries, shape, source_at=source_at)
                self._record_events(frame, entries, now)
            except Exception as exc:
                self._notify("身份分析失败：%s" % exc)
            finally:
                self.last_identity_ms = (time.monotonic() - started) * 1000.0
            with self._identity_lock:
                if self._identity_pending is None:
                    self._identity_event.clear()

    def _attach_identities(self, entries: List[FaceEntry], detections, now: float) -> None:
        if getattr(self, '_dense', None) is not None:
            return self._dense.attach(self, entries, detections, now)
        """居民识别：按 recognition_period_ms 限频，避免每帧都跑一次特征提取。"""
        owners = []
        if self._owner_source is not None:
            try:
                owners = self._owner_source() or []
            except Exception:
                owners = []
        # 只跟"当前算法版本"的特征比对，旧特征提示用户重新采集
        from opi_host.vision_embedding import descriptor_for

        current = descriptor_for(self.model_kind)
        usable = []
        stale = 0
        for item in owners:
            if len(item) >= 4 and item[3] != current:
                stale += 1
                continue
            usable.append(item)
        if stale and not self._stale_notice:
            self._stale_notice = True
            self._notify(
                "有 %d 条住户特征来自旧算法（不等于 %s），无法与新特征比对，"
                "请到采集页重新登记" % (stale, current)
            )
        if not usable:
            for entry in entries:
                entry.recognized = False
            return
        if (now - self._recognition_at) * 1000.0 < self.cfg.recognition_period_ms:
            # 复用上一轮的身份，按 IoU 对应到新检测（每人各自对应，绝不串人）
            with self._entry_lock:
                previous = list(self._entries)
            taken = set()
            for entry in entries:
                best = _overlap_entry(entry.box, previous, taken)
                if best is not None:
                    entry.name, entry.owner_id, entry.score = best.name, best.owner_id, best.score
                    entry.is_owner, entry.recognized = best.is_owner, best.recognized
                    entry.vector = best.vector
                    taken.add(id(best))
            return
        self._recognition_at = now
        # 降级特征用 fallback_threshold（0.65），ONNX 用 match_threshold（0.45）
        threshold = float(self.cfg.match_threshold)
        if (self.model_kind or "fallback") == "fallback":
            threshold = float(self.cfg.fallback_threshold)
        margin = float(self.cfg.match_margin)

        # ---- 1. 一次 batch 把所有脸变成特征（3 张脸一次推理，省两次前向） ----
        faces, owners_of_face = [], []
        for index, (entry, det) in enumerate(zip(entries, detections)):
            face = getattr(det, "face", None)
            if face is None or getattr(face, "size", 0) == 0:
                continue
            faces.append(face)
            owners_of_face.append(index)
        if not faces:
            for entry in entries:
                entry.recognized = False
            return
        started = time.monotonic()
        try:
            vectors = self._embed_batch(self.model_kind or "fallback", self.model, faces)
        except Exception as exc:  # batch 失败 → 逐张（embedding_batch 内部已兜过一层）
            self._notify("批量取特征失败，逐张重试：%s" % exc)
            vectors = []
            for face in faces:
                try:
                    vectors.append(self.embed(face))
                except Exception:
                    vectors.append(None)
        self.last_embed_ms = (time.monotonic() - started) * 1000.0 / max(1, len(faces))

        # ---- 2. 算完整得分矩阵（face x owner） ----
        owner_ids = [item[0] for item in usable]
        owner_names = [item[1] for item in usable]
        matrix = []
        for position, index in enumerate(owners_of_face):
            entry = entries[index]
            vector = vectors[position] if position < len(vectors) else None
            if vector is None:
                # Preserve one-to-one face/vector indexing on extraction errors.
                continue
            vector = self._smooth_vector(entry.box, vector)
            entry.vector = vector
            row = []
            for item in usable:
                try:
                    row.append(float(np.dot(vector, item[2])))
                except Exception:
                    row.append(-1.0)
            matrix.append((index, row))

        # ---- 3. 一对一贪心分配：同一个人不会被两张脸同时认领 ----
        # 这一步是"两个人被识别成同一个对象"的正面修复：即使 A、B 对同一住户都有 0.7
        # 的高分，也只有更高分的那张脸能拿到这个住户，另一张明确变成陌生人。
        candidates = []
        rows = {}
        for face_index, row in matrix:
            rows[face_index] = row
            for owner_index, score in enumerate(row):
                candidates.append((score, face_index, owner_index))
        candidates.sort(key=lambda item: (-item[0], item[1], item[2]))
        assigned_face, assigned_owner = {}, set()
        for score, face_index, owner_index in candidates:
            if face_index in assigned_face or owner_index in assigned_owner:
                continue
            if score < threshold:
                break  # 已按分数降序，后面的都不达标
            runner_up = _second_best(rows[face_index], owner_index)
            if score - runner_up < margin:
                continue  # 第一名与第二名太接近：认不出胜过认错
            assigned_face[face_index] = (owner_index, score)
            assigned_owner.add(owner_index)

        for face_index, row in matrix:
            entry = entries[face_index]
            best = max(row) if row else 0.0
            entry.score = max(0.0, min(1.0, float(best)))
            entry.recognized = True  # 识别过（无论命中）→ 界面画橙色/绿色框
            hit = assigned_face.get(face_index)
            if hit is not None:
                owner_index, score = hit
                entry.owner_id, entry.name, entry.is_owner = (
                    owner_ids[owner_index],
                    owner_names[owner_index],
                    True,
                )
                entry.score = max(0.0, min(1.0, float(score)))
            else:
                # 记住"第二名离得多近"，界面/日志能看出"差一点就误认"
                entry.margin = entry.score - _second_best(row)

    def _smooth_vector(self, box, vector):
        """把当前描述子和历史里同一位置的描述子取均值（提升同人稳定性）。

        注意：同一位置换人时不能把两个人的特征平均成"中间人"（那会让两个人都更像/更不
        像）。所以只有当前向量与历史均值余弦 >= 0.5 时才参与平均，否则以新向量重置。
        """
        matched = [vector]
        for old_box, old_vector in list(self._vector_history):
            if _iou(box, old_box) < 0.45:
                continue
            try:
                if float(np.dot(vector, old_vector)) < 0.5:
                    continue  # 同位置换人了，不参与平均
            except Exception:
                continue
            matched.append(old_vector)
        average = np.mean(np.stack(matched), axis=0)
        norm = float(np.linalg.norm(average))
        if norm <= 0:
            return vector
        self._vector_history.append((tuple(box), average / norm))
        return average / norm

    def set_event_sink(self, sink) -> None:
        """注入"写识别历史"的回调：sink({kind, owner_id, name, score, frame, ...})。"""
        self._event_sink = sink

    def set_stranger_source(self, source) -> None:
        """注入"读取已建档陌生人特征"的回调：source() -> [{'stranger_id','embedding',...}]。"""
        self._stranger_source = source

    def _strangers(self) -> List[dict]:
        """已建档陌生人 = 数据库里的（每 3s 刷新）+ 本线程刚建但还没回读到的。"""
        records: List[dict] = []
        if self._stranger_source is not None:
            try:
                records = list(self._stranger_source() or [])
            except Exception:
                records = []
        seen = {record.get("stranger_id") for record in records}
        with self._stranger_lock:
            for record in self._local_strangers:
                if record.get("stranger_id") not in seen:
                    records.append(record)
        return records

    def _remember_stranger(self, stranger_id: str, vector) -> None:
        with self._stranger_lock:
            self._local_strangers.append(
                {
                    "stranger_id": stranger_id,
                    "embedding": vector,
                    "embedded_ok": True,
                    "embedding_ok": True,
                    "descriptor": self.descriptor,
                }
            )
            if len(self._local_strangers) > 64:
                del self._local_strangers[:-64]

    def _record_events(self, frame, entries: List[FaceEntry], now: float) -> None:
        if getattr(self, '_dense', None) is not None:
            return self._dense.record_events(self, frame, entries, now)
        """把识别结果写进历史：住户 30s 一条；陌生人按人归并，不再按 position 去重。

        陌生人这一支是本次改造的重点：
        - 先用特征跟已建档的陌生人比，命中就只累加 hits（同一人只有一条档案）；
        - 没命中要连续 stranger_cluster_frames 帧稳定才新建，单帧噪声不建档；
        - 事件里带上 stranger_id，历史页才能按人聚合。
        """
        if self._event_sink is None:
            return
        stranger_gap = max(2.0, float(self.cfg.dedupe_seconds))
        has_stranger = any(entry.recognized and not entry.is_owner for entry in entries)
        records = self._strangers() if has_stranger else []
        for entry in entries:
            if not entry.recognized:
                continue
            is_new = False
            if entry.is_owner:
                key = ("owner", entry.owner_id)
                gap = 30.0
                stranger_id = None
                kind = "owner"
            else:
                stranger_id, _score = cluster_existing(
                    entry.vector, records, float(self.cfg.stranger_threshold), self.descriptor
                )
                if stranger_id is None:
                    # 攒够 stranger_cluster_frames 帧、且特征稳定，才算"确认过的陌生人"
                    confirmed = self._pending.feed(position_key(entry.box), entry.vector, now)
                    if confirmed is None:
                        # 尚未确认：记一条 kind='unrecognized'（谁都说不上是谁），
                        # 按位置 + dedupe_seconds 去重，绝不再 8 秒一条刷屏
                        kind = "unrecognized"
                        stranger_id = None
                        key = ("position",) + position_key(entry.box)
                        gap = stranger_gap
                    else:
                        entry.vector = confirmed
                        stranger_id = self._new_stranger_id()
                        self._remember_stranger(stranger_id, confirmed)
                        kind = "stranger"
                        key = ("stranger", stranger_id)
                        gap = stranger_gap
                        is_new = True
                else:
                    kind = "stranger"
                    key = ("stranger", stranger_id)
                    gap = stranger_gap
                    is_new = False
            if now - self._event_seen.get(key, 0.0) < gap:
                continue
            self._event_seen[key] = now
            if len(self._event_seen) > 512:
                self._event_seen.clear()
            try:
                self._event_sink(
                    {
                        "kind": kind,
                        "owner_id": entry.owner_id or None,
                        "name": entry.name or None,
                        "score": max(0.0, min(1.0, float(entry.score))),
                        "frame": frame,
                        "vector": entry.vector,
                        "descriptor": self.descriptor,
                        "stranger_id": stranger_id,
                        "new": bool(kind == "stranger" and is_new),
                        "box": tuple(int(v) for v in entry.box),
                    }
                )
            except Exception:
                pass

    def _new_stranger_id(self) -> str:
        stamp = time.strftime("%Y%m%d-%H%M%S")
        self._stranger_seq = getattr(self, "_stranger_seq", 0) + 1
        return "S%s-%02d" % (stamp, self._stranger_seq % 100)

    def _publish(self, entries: List[FaceEntry], shape, source_at=None) -> None:
        with self._entry_lock:
            self._entries = list(entries)
            self._published_at = time.monotonic()
            self._source_at = self._published_at if source_at is None else source_at
            self._source_shape = (int(shape[0]), int(shape[1]))
            cache=getattr(self,'_identity_cache',{})
            for entry in entries:
                if getattr(entry,'geometry_id',0):
                    cache[entry.geometry_id]=(self._source_at,copy(entry),self._published_at)
            now=time.monotonic()
            self._identity_cache={key:value for key,value in cache.items() if now-value[0]<=.75}

    def latest_detections(self, max_age_ms: Optional[int] = None):
        """界面调用：返回 (entries, age_ms, stale)，只读内存，不做检测。"""
        limit = self.cfg.detect_max_age_ms if max_age_ms is None else max_age_ms
        with self._entry_lock:
            entries = list(self._entries)
            published = self._source_at or self._published_at
        age = (time.monotonic() - published) * 1000.0 if published else float("inf")
        stale = age > limit
        return ([] if stale else entries), age, stale

    def _publish_tracking(self, entries, shape, source_at,frame=None,frame_id=None,detected_at=None):
        with self._entry_lock:
            self._tracking_entries=list(entries)
            self._tracking_at=source_at
            self._tracking_shape=(int(shape[0]),int(shape[1]))
            self._tracking_seq+=1
            self._tracking_frame=frame
            self._tracking_capture_id=frame_id
            self._tracking_detected_at=detected_at
            self._tracking_published_at=time.monotonic()

    def latest_preview_sample(self):
        """Fresh geometry + same-exposure image; identity never delays a box.

        Cached identity is joined only by its geometry ID, never nearest face.
        No old geometry is retained to disguise an actual detection miss.
        """
        with self._entry_lock:
            frame=self._tracking_frame;stamp=self._tracking_at;seq=self._tracking_seq
            entries=[copy(entry) for entry in self._tracking_entries]
            cache=dict(self._identity_cache)
        age=(time.monotonic()-stamp)*1000. if stamp else float('inf')
        stale=age>self.cfg.detect_max_age_ms
        if stale:return None,[],age,True,seq
        now=time.monotonic()
        fields=('name','owner_id','score','is_owner','recognized','margin','dense_state','status_text')
        for entry in entries:
            identity=cache.get(entry.geometry_id)
            if identity is not None and 0<=now-identity[0]<=.75:
                for name in fields:
                    if hasattr(identity[1],name):setattr(entry,name,getattr(identity[1],name))
        return frame,entries,age,False,seq

    def latest_tracking_sample(self):
        with self._entry_lock:
            entries=list(self._tracking_entries)
            stamp=self._tracking_at
            seq=self._tracking_seq
            shape=self._tracking_shape
        age=(time.monotonic()-stamp)*1000. if stamp else float('inf')
        stale=age>self.cfg.detect_max_age_ms
        return ([] if stale else entries),age,stale,seq,shape

    def latest_tracking_trace_sample(self):
        """The existing geometry sample and its timing metadata, under one lock.

        Captures are stamped after software read completion. Cached identity is
        joined only by geometry ID; its own source/completion times stay visible.
        No face vectors, phone numbers or resident names enter timing evidence.
        """
        with self._entry_lock:
            now=time.monotonic()
            entries=list(self._tracking_entries)
            stamp=self._tracking_at
            seq=self._tracking_seq
            shape=self._tracking_shape
            trace={'source_id':seq,'capture_id':self._tracking_capture_id,
                   'source_at':stamp or None,
                   'capture_timestamp_kind':'software_capture_completion',
                   'detection_completed_at':self._tracking_detected_at,
                   'geometry_published_at':self._tracking_published_at,
                   'identity_completed_at':self._published_at or None,
                   'identity_samples':[]}
            for entry in entries:
                cached=self._identity_cache.get(getattr(entry,'geometry_id',0))
                identity=cached[1] if cached and 0<=now-cached[0]<=.75 else None
                owner_id=str(getattr(identity,'owner_id','') or '')
                trace['identity_samples'].append({
                    'geometry_id':getattr(entry,'geometry_id',0),
                    'source_at':cached[0] if identity else None,
                    'completed_at':cached[2] if identity and len(cached)>2 else None,
                    'owner_ref':hashlib.sha256(owner_id.encode('utf-8')).hexdigest()[:16]
                                if identity and identity.is_owner and owner_id else None,
                    'state':str(getattr(identity,'dense_state','pending')),
                    'is_owner':bool(identity and identity.is_owner),
                    'score':float(identity.score) if identity else None})
        age=(now-stamp)*1000. if stamp else float('inf')
        stale=age>self.cfg.detect_max_age_ms
        return ([] if stale else entries),age,stale,seq,shape,trace

    def _publish_landmarks(self, samples, shape, source_at, frame_id):
        # Read-only landmark consumers share the existing detection result.
        # Identity may later attach .vector; geometry itself is never mutated.
        with self._entry_lock:
            self._landmark_samples = tuple(samples)
            self._landmark_source_at = source_at
            self._landmark_frame_id = frame_id
            self._landmark_shape = tuple(shape)

    def latest_landmark_sample(self):
        """Return (samples, age_ms, stale, exposure_id, source_shape)."""
        with self._entry_lock:
            samples = self._landmark_samples
            stamp = self._landmark_source_at
            frame_id = self._landmark_frame_id
            shape = self._landmark_shape
        age = (time.monotonic()-stamp)*1000. if stamp else float('inf')
        stale = age > self.cfg.detect_max_age_ms
        return ([] if stale else list(samples)), age, stale, frame_id, shape

    def latest_enrollment_sample(self):
        """Return one aligned exposure for enrollment without running inference.

        Camera frames are immutable after publication. Geometry and samples
        publish separately, so refuse the tiny interval between those writes.
        """
        with self._entry_lock:
            frame=self._tracking_frame;stamp=self._landmark_source_at
            samples=self._landmark_samples;frame_id=self._landmark_frame_id
            aligned=bool(stamp and stamp==self._tracking_at and frame is not None)
        age=(time.monotonic()-stamp)*1000. if stamp else float('inf')
        stale=not aligned or age>self.cfg.detect_max_age_ms
        return (None,[],age,True,frame_id) if stale else (frame,list(samples),age,False,frame_id)

    # ---------- 状态 ----------
    def status(self) -> dict:
        dense_pipeline = getattr(getattr(self, "_dense", None), "pipeline", None)
        with self._entry_lock:
            visible_ids=[entry.geometry_id for entry in self._tracking_entries]
        tracks=getattr(self,'_face_tracks',None)
        return {
            "ready": self.ready,
            "model_kind": self.model_kind,
            "model_path": self.cfg.model_path,
            "descriptor": self.descriptor,
            "backend_text": self.backend_text,
            "npu_available": self.npu_available,
            "npu_used": self.npu_used,
            "npu_message": self.npu_message,
            "error": self.load_error,
            "detector_error": self.detector_error,
            "threshold": self._dense.matcher.config.high if getattr(self, "_dense", None) is not None else self.cfg.fallback_threshold
            if (self.model_kind or "fallback") == "fallback"
            else self.cfg.match_threshold,
            "detect_ms": self.last_detect_ms,
            "detect_fps": self.detect_fps,
            "analyzed_frames": self.analyzed_frames,
            "analyzer": self.analyzer_running,
            # Runtime proof that the adaptive detector is really using the
            # high-resolution branch.  Geometry only; never expose identity.
            "detection_width": int(getattr(dense_pipeline, "last_detection_width", 0) or 0),
            "long_range": bool(getattr(dense_pipeline, "long_range_active", False)),
            "roi_active": bool(getattr(dense_pipeline, "roi_active", False)),
            "detection_region": getattr(dense_pipeline, "last_detection_region", None),
            "embed_backend": self.embed_backend,
            "embed_ms": self.last_embed_ms,
            "faces": self.last_face_count,
            "identity_ms": self.last_identity_ms,
            "identity_dropped": self.identity_dropped,
            "primary_id": tracks.primary_id if tracks else None,
            "visible_geometry_ids": visible_ids,
            "preview_source": "geometry_exposure",
            "roi_global_each_frame": bool(getattr(dense_pipeline,'config',{}).get('roi_global_each_frame',False)),
        }

    def summary(self) -> str:
        if not self.ready:
            return "模型加载中…"
        kind = self.backend_text or (self.model_kind or "fallback")
        threshold = (
            self.cfg.fallback_threshold
            if (self.model_kind or "fallback") == "fallback"
            else self.cfg.match_threshold
        )
        if getattr(self, '_dense', None) is not None: threshold = self._dense.matcher.config.high
        parts = ["特征 %s" % kind, "阈值 %.2f" % threshold]
        if self.last_embed_ms > 0:
            parts.append("%.1fms/张" % self.last_embed_ms)
        if self.cfg.match_margin > 0:
            parts.append("间隔 %.2f" % self.cfg.match_margin)
        return "｜".join(parts)


def _iou(a, b) -> float:
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    left, top = max(ax, bx), max(ay, by)
    right, bottom = min(ax + aw, bx + bw), min(ay + ah, by + bh)
    if right <= left or bottom <= top:
        return 0.0
    inter = (right - left) * (bottom - top)
    union = aw * ah + bw * bh - inter
    return inter / float(union) if union > 0 else 0.0


def _second_best(row: Sequence[float], exclude: int = -1) -> float:
    """一行得分里除 exclude 之外的最大值（没有第二列时返回 0）。"""
    best = 0.0
    for index, value in enumerate(row):
        if index == exclude:
            continue
        if value > best:
            best = value
    return best


def _overlap_entry(box, entries: Sequence[FaceEntry], taken=None, minimum: float = 0.3) -> Optional[FaceEntry]:
    """按 IoU 找上一轮对应的框；taken 里的（id）已被别的脸认领，避免多人共用一条身份。"""
    best, best_score = None, minimum
    for entry in entries:
        if taken and id(entry) in taken:
            continue
        score = _iou(box, entry.box)
        if score >= best_score:
            best, best_score = entry, score
    return best
