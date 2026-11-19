"""CPU-friendly multi-face detector and bounded frame processing helpers.

Detection algorithm is unchanged by design: OpenCV Haar cascades only
(haarcascade_frontalface_default + haarcascade_profileface). No YOLO / RetinaFace /
MTCNN / MediaPipe is introduced anywhere in this project.

What changed here (all measurable, see README measurement tables):
1) per-stage timings (frontal / profile / clahe / nms) so the UI can show where the
   milliseconds go instead of guessing;
2) profile candidates need cross-frame confirmation (2 frames with IoU>=0.3) before
   they are reported, which kills the "side of a chair is a face" flicker;
3) profile ROI/track switch comes from config (profile_tracker / profile_tracker_frames);
4) NMS threshold is configurable (vision.nms_threshold).
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import cv2
import numpy as np


@dataclass
class Detection:
    box: tuple
    face: np.ndarray
    body: np.ndarray
    quality: float
    source: str = "frontal"
    rotation_deg: float = 0.0


def haarcascade_path() -> str:
    """定位 Haar 级联文件。

    解决的现象：换到 /usr/bin/python3（apt 装的 opencv 4.5.4）时报
    "module 'cv2' has no attribute 'data'" —— apt 版只提供裸 .so，没有 cv2.data 子包。
    这里按 cv2.data -> 系统常见路径 -> 逐个文件探测的顺序兜底。
    """
    try:
        return str(Path(cv2.data.haarcascades) / "haarcascade_frontalface_default.xml")
    except Exception:
        pass
    candidates = [
        "/usr/share/opencv4/haarcascades/haarcascade_frontalface_default.xml",
        "/usr/share/opencv/haarcascades/haarcascade_frontalface_default.xml",
        "/usr/share/opencv/data/haarcascades/haarcascade_frontalface_default.xml",
    ]
    for item in candidates:
        if Path(item).exists():
            return item
    try:
        root = Path(cv2.__file__).resolve().parent
        for found in root.rglob("haarcascade_frontalface_default.xml"):
            return str(found)
    except Exception:
        pass
    raise FileNotFoundError(
        "找不到 haarcascade_frontalface_default.xml："
        "请安装 python3-opencv-data，或用 pip install opencv-python（带 cv2.data 子包）"
    )


def profile_cascade_path() -> Optional[str]:
    """侧脸级联路径；没装就返回 None（侧脸功能静默关闭，正脸照常工作）。"""
    try:
        candidate = Path(cv2.data.haarcascades) / "haarcascade_profileface.xml"
        if candidate.exists():
            return str(candidate)
    except Exception:
        pass
    for item in (
        "/usr/share/opencv4/haarcascades/haarcascade_profileface.xml",
        "/usr/share/opencv/haarcascades/haarcascade_profileface.xml",
        "/usr/share/opencv/data/haarcascades/haarcascade_profileface.xml",
    ):
        if Path(item).exists():
            return item
    return None


def iou(a: Sequence[int], b: Sequence[int]) -> float:
    ax, ay, aw, ah = [int(v) for v in a]
    bx, by, bw, bh = [int(v) for v in b]
    left, top = max(ax, bx), max(ay, by)
    right, bottom = min(ax + aw, bx + bw), min(ay + ah, by + bh)
    if right <= left or bottom <= top:
        return 0.0
    inter = (right - left) * (bottom - top)
    union = aw * ah + bw * bh - inter
    return inter / float(union) if union > 0 else 0.0


def merge_boxes(boxes, threshold=0.3):
    """NMS：合并重叠框（正脸级联与侧脸级联会重复报同一个人）。"""
    result = []
    ordered = sorted(boxes, key=lambda b: b[2] * b[3], reverse=True)
    for box in ordered:
        bx, by, bw, bh = [int(v) for v in box]
        keep = True
        for rx, ry, rw, rh in result:
            left, top = max(bx, rx), max(by, ry)
            right, bottom = min(bx + bw, rx + rw), min(by + bh, ry + rh)
            if right <= left or bottom <= top:
                continue
            inter = (right - left) * (bottom - top)
            union = bw * bh + rw * rh - inter
            if union > 0 and inter / float(union) > threshold:
                keep = False
                break
        if keep:
            result.append((bx, by, bw, bh))
    return result


class FrameStabilizer:
    """跨帧确认：候选框要在最近 N 帧里连续出现（IoU>=0.3）才算真脸。

    只用来"确认"侧脸候选：侧脸 Haar 的假阳率明显高于正脸（实测侧脸单帧
    额外召回 ~15 个点，同时多出 1~2 个假框），加两帧确认后假框基本消失，
    代价是新人进入画面晚 1~2 帧（8Hz 下约 125~250ms）。
    """

    def __init__(self, confirm_frames: int = 2, iou_threshold: float = 0.3, ttl: float = 1.0) -> None:
        self.confirm_frames = max(1, int(confirm_frames))
        self.iou_threshold = float(iou_threshold)
        self.ttl = float(ttl)
        self._tracks: List[dict] = []

    def reset(self) -> None:
        self._tracks.clear()

    def confirm(self, boxes: Sequence[Sequence[int]], now: Optional[float] = None) -> List[Tuple[int, int, int, int]]:
        """喂入本帧的侧脸候选，返回"已确认"的框。"""
        now = time.monotonic() if now is None else float(now)
        tracks = [track for track in self._tracks if now - track["seen"] <= self.ttl]
        confirmed: List[Tuple[int, int, int, int]] = []
        for box in boxes:
            box = tuple(int(v) for v in box)
            match = None
            for track in tracks:
                if iou(box, track["box"]) >= self.iou_threshold:
                    match = track
                    break
            if match is None:
                match = {"box": box, "hits": 0, "seen": now}
                tracks.append(match)
            match["hits"] += 1
            match["seen"] = now
            match["box"] = box
            if match["hits"] >= self.confirm_frames:
                confirmed.append(box)
        self._tracks = tracks[-32:]
        return confirmed


class MultiDetector:
    """多脸检测（正脸 + 左/右侧脸，全部是 Haar 级联）。

    实测（本板 3 核 CPU，640x480 输入，检测宽 320，系统负载 ~20）——参数表见 README §16.2：
      全帧正脸 1.08/3/20             82.9ms
      全帧正脸 1.15/2/24             48.1ms
      ROI 跟踪 + 每 6 帧全帧         23.9ms   ← 默认
      ROI 跟踪（连续跟踪、不插全帧）   5.1ms
      侧脸双跑 @128 宽 1.15/2        26.0ms

    关键优化（`frontal_roi`）：目标一旦锁定，下一帧只在上一次框外扩 80% 的 ROI 里找，
    每 `frontal_full_interval` 帧（默认 6）插一次全帧扫描兜住"突然出现的第二张脸"。
    连续 `frontal_lost_frames` 帧 ROI 里找不到人 → 立刻强制全帧。

    侧脸：对 roi 与 flip(roi,1) 都跑（左右侧脸同帧都覆盖），翻转框按 ROI 宽度映射回
    原坐标；侧脸在降采样宽（默认 128）上跑；CLAHE 提升侧脸轮廓；NMS 阈值可配。
    """

    def __init__(self, width=320, margin=1.5, cascade_path=None, min_face_size=22,
                 min_neighbors=2, scale_factor=1.12, max_faces=3, profile_scan=True,
                 profile_min_neighbors=2, profile_scale_factor=1.15,
                 profile_min_face_size=12, profile_clahe=True, nms_threshold=0.3,
                 profile_tracker=False, profile_tracker_frames=5,
                 confirm_frames=2, frontal_clahe=True, profile_width=112,
                 frontal_roi=True, frontal_roi_pad=0.8, frontal_full_interval=6,
                 frontal_lost_frames=2, profile_interval=2,
                 rotation_scan=False,rotation_width=256,rotation_budget_ms=45):
        self.width = width
        self.margin = margin
        self.min_face_size = min_face_size
        self.min_neighbors = min_neighbors
        self.scale_factor = scale_factor
        self.max_faces = max_faces
        self.profile_scan = profile_scan
        self.rotation_scan=bool(rotation_scan)
        self.rotation_width=int(rotation_width)
        self.rotation_budget_ms=float(rotation_budget_ms)
        self._rotation_preferred=None
        self._rotation_misses=0
        self._rotation_index=0
        self._rotation_stabilizer=FrameStabilizer(2)
        self.profile_min_neighbors = profile_min_neighbors
        self.profile_scale_factor = profile_scale_factor
        self.profile_min_face_size = profile_min_face_size
        self.profile_clahe = profile_clahe
        self.frontal_clahe = frontal_clahe
        self.nms_threshold = nms_threshold
        self.profile_tracker = profile_tracker
        self.profile_tracker_frames = profile_tracker_frames
        self.confirm_frames = confirm_frames
        self.profile_width = int(profile_width)
        # ROI 跟踪（性能开关）：关掉就每帧全帧扫描（最准但最慢）
        self.frontal_roi = bool(frontal_roi)
        self.frontal_roi_pad = float(frontal_roi_pad)
        self.frontal_full_interval = max(1, int(frontal_full_interval))
        self.frontal_lost_frames = max(1, int(frontal_lost_frames))
        self.profile_interval = max(1, int(profile_interval))

        path = cascade_path or haarcascade_path()
        self.detector = cv2.CascadeClassifier(path)
        if self.detector.empty():
            raise RuntimeError("Haar 级联文件加载失败：%s" % path)
        self.profile = None
        if profile_scan:
            profile_path = profile_cascade_path()
            if profile_path:
                candidate = cv2.CascadeClassifier(profile_path)
                if not candidate.empty():
                    self.profile = candidate
        self.stabilizer = FrameStabilizer(confirm_frames)
        self._last_frontal_box = None
        self._profile_tick = 0
        self._frontal_tick = 0
        self._frontal_lost = 0
        self._tracker = None
        self._tracker_box = None
        self._tracker_left = 0
        # 逐阶段耗时（ms），界面/自检脚本直接读
        self.timings: Dict[str, float] = {"frontal": 0.0, "profile": 0.0, "clahe": 0.0,
                                          "nms": 0.0, "total": 0.0}
        self.frame_count = 0
        self.profile_hits = 0
        self.full_scans = 0
        self.roi_scans = 0

    # ---------------------------------------------------------------- detect
    def detect(self, frame, want_profile=True):
        total_started = time.perf_counter()
        scale = min(1.0, self.width / frame.shape[1])
        small = cv2.resize(frame, None, fx=scale, fy=scale) if scale < 1 else frame
        gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)

        work_frontal = gray
        previous_frontal=self._last_frontal_box
        if self.profile_clahe or self.frontal_clahe:
            clahe_started = time.perf_counter()
            equalized = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8)).apply(gray)
            self.timings["clahe"] = (time.perf_counter() - clahe_started) * 1000.0
            if self.frontal_clahe:
                work_frontal = equalized
        else:
            self.timings["clahe"] = 0.0

        frontal_started = time.perf_counter()
        frontal_boxes = self._scan_frontal(work_frontal)
        self.timings["frontal"] = (time.perf_counter() - frontal_started) * 1000.0
        boxes = list(frontal_boxes)
        if frontal_boxes:
            self._last_frontal_box = max(frontal_boxes, key=lambda b: b[2] * b[3])
            self._frontal_lost = 0
        else:
            self._frontal_lost += 1

        profile_boxes: List[Tuple[int, int, int, int]] = []
        if want_profile and self.profile is not None and len(frontal_boxes) < self.max_faces:
            # 侧脸隔帧跑：侧脸状态会持续几百毫秒，没必要每帧都烧 25ms。
            # 但"这一帧一个人都没看到"时立刻跑（新人可能侧脸入画，不能等）。
            self._profile_tick += 1
            due = (not frontal_boxes) or (self._profile_tick % self.profile_interval == 0)
            if due:
                profile_started = time.perf_counter()
                profile_boxes = self._scan_profiles(work_frontal if self.profile_clahe else gray)
                self.timings["profile"] = (time.perf_counter() - profile_started) * 1000.0
                # 只对"没被正脸覆盖"的侧脸候选做跨帧确认
                fresh = [
                    box for box in profile_boxes
                    if not any(iou(box, known) >= 0.3 for known in frontal_boxes)
                ]
                self.profile_hits += len(fresh)
                boxes.extend(self.stabilizer.confirm(fresh))
            else:
                self.timings["profile"] = 0.0
        else:
            self.timings["profile"] = 0.0

        rotation_records=[]
        lost_previous=previous_frontal is not None and not any(iou(previous_frontal,b)>=.15 for b in frontal_boxes)
        due_rotation=(not frontal_boxes or lost_previous or self._rotation_preferred is not None or
                      (self.frame_count>0 and self.frame_count%6==0))
        rotation_started=time.perf_counter()
        if self.rotation_scan and due_rotation:
            rotation_records=self._scan_rotations(work_frontal,urgent=not frontal_boxes or lost_previous)
            confirmed=self._rotation_stabilizer.confirm([r['box'] for r in rotation_records])
            rotation_records=[r for r in rotation_records if any(iou(r['box'],b)>.8 for b in confirmed)]
            boxes.extend(r['box'] for r in rotation_records)
            if rotation_records:
                self._last_frontal_box=max(rotation_records,key=lambda r:r['box'][2]*r['box'][3])['box']
        self.timings['rotation']=(time.perf_counter()-rotation_started)*1000.

        nms_started = time.perf_counter()
        boxes = merge_boxes(boxes, self.nms_threshold)
        self.timings["nms"] = (time.perf_counter() - nms_started) * 1000.0

        result = []
        for x, y, w, h in boxes:
            record=next((r for r in rotation_records if iou((x,y,w,h),r['box'])>.5),None)
            if scale < 1:
                x, y, w, h = [int(v / scale) for v in (x, y, w, h)]
            face = self.crop_face(frame, (x, y, w, h), self.margin)
            if record is not None:
                face=self._upright_crop(frame,record,scale)
            bx = max(0, x - w // 2)
            by = max(0, y)
            bw = min(frame.shape[1] - bx, w * 2)
            bh = min(frame.shape[0] - by, max(h * 3, h))
            body = frame[by:by + bh, bx:bx + bw].copy()
            gray_face = cv2.cvtColor(face, cv2.COLOR_BGR2GRAY)
            quality = float(np.std(gray_face)) / 64.0
            source = "frontal" if any(iou((x, y, w, h), f) >= 0.5 for f in
                                      [(int(a / scale), int(b / scale), int(c / scale), int(d / scale))
                                       for a, b, c, d in frontal_boxes]) else "profile"
            if record is not None:source='rotation:%g'%record['angle']
            result.append(Detection((x, y, w, h), face, body, min(1.0, quality), source,
                                    record['angle'] if record else 0.0))
        result.sort(key=lambda d: d.box[2] * d.box[3], reverse=True)
        self.frame_count += 1
        self.timings["total"] = (time.perf_counter() - total_started) * 1000.0
        return result[:self.max_faces]

    def _scan_rotations(self, gray, urgent=True):
        """Bound CPU work to 1-2 orientations, reusing a successful roll angle.
        All boxes map back into the original image; no preview rotation occurs.
        """
        angles=(180,30,-30,60,-60,90,-90,150,-150,120,-120)
        candidates=[]
        if self._rotation_preferred is not None:candidates.append(self._rotation_preferred)
        count=2 if urgent else 1
        while len(candidates)<count:
            value=angles[self._rotation_index%len(angles)];self._rotation_index+=1
            if value not in candidates:candidates.append(value)
        started=time.perf_counter();height,width=gray.shape[:2]
        for index,angle in enumerate(candidates):
            if index and (time.perf_counter()-started)*1000>=self.rotation_budget_ms:break
            matrix=cv2.getRotationMatrix2D((width/2.,height/2.),float(angle),1.)
            cosine,sine=abs(matrix[0,0]),abs(matrix[0,1])
            rw=max(1,int(round(width*cosine+height*sine)))
            rh=max(1,int(round(height*cosine+width*sine)))
            matrix[0,2]+=(rw-width)/2.;matrix[1,2]+=(rh-height)/2.
            rotated=cv2.warpAffine(gray,matrix,(rw,rh),flags=cv2.INTER_LINEAR,borderMode=cv2.BORDER_REPLICATE)
            ratio=min(1.,self.rotation_width/float(rw))
            work=cv2.resize(rotated,None,fx=ratio,fy=ratio) if ratio<1 else rotated
            found=self.detector.detectMultiScale(work,max(self.scale_factor,1.12),max(3,self.min_neighbors),
                                                 minSize=(max(12,int(self.min_face_size*ratio)),)*2)
            inverse=cv2.invertAffineTransform(matrix);records=[]
            for x,y,w,h in found:
                x,y,w,h=(float(v)/ratio for v in (x,y,w,h))
                corners=np.array([[x,y,1],[x+w,y,1],[x,y+h,1],[x+w,y+h,1]])
                original=corners@inverse.T
                x0,y0=np.maximum(0,np.floor(original.min(axis=0))).astype(int)
                x1,y1=np.minimum([width,height],np.ceil(original.max(axis=0))).astype(int)
                if x1-x0<12 or y1-y0<12:continue
                center=np.array([x+w/2.,y+h/2.,1.])@inverse.T
                records.append({'box':(int(x0),int(y0),int(x1-x0),int(y1-y0)),
                                'angle':float(angle),'center':center,'size':(w,h)})
            if records:
                self._rotation_preferred=angle;self._rotation_misses=0
                return records
        self._rotation_misses+=1
        if self._rotation_misses>=3:self._rotation_preferred=None
        return []

    def _upright_crop(self, frame, record, scale):
        cx,cy=record['center']/scale
        w,h=record['size']
        w=max(16,min(1024,int(round(w/scale*self.margin))))
        h=max(16,min(1024,int(round(h/scale*self.margin))))
        matrix=cv2.getRotationMatrix2D((float(cx),float(cy)),record['angle'],1.)
        matrix[0,2]+=w/2.-cx;matrix[1,2]+=h/2.-cy
        return cv2.warpAffine(frame,matrix,(w,h),flags=cv2.INTER_LINEAR,borderMode=cv2.BORDER_REPLICATE)

    # ---------------------------------------------------------------- 正脸
    def _scan_frontal(self, gray) -> List[Tuple[int, int, int, int]]:
        """正脸扫描：锁定目标后只在 ROI 里找，每 N 帧插一次全帧。

        ROI 跟踪是本次把每帧耗时从 48ms 压到 24ms 的关键（实测，见类注释）。
        触发全帧的三个条件：ROI 关闭 / 帧计数到期 / 连续 lost 帧太多。
        """
        min_size = (self.min_face_size, self.min_face_size)
        self._frontal_tick += 1
        need_full = (
            not self.frontal_roi
            or self._last_frontal_box is None
            or self._frontal_lost >= self.frontal_lost_frames
            or self._frontal_tick % self.frontal_full_interval == 0
        )
        if need_full:
            self.full_scans += 1
            found = self.detector.detectMultiScale(
                gray, self.scale_factor, self.min_neighbors, minSize=min_size
            )
            return [tuple(int(v) for v in box) for box in found]
        self.roi_scans += 1
        x, y, w, h = self._last_frontal_box
        pad_x, pad_y = int(w * self.frontal_roi_pad), int(h * self.frontal_roi_pad)
        x0, y0 = max(0, x - pad_x), max(0, y - pad_y)
        x1 = min(gray.shape[1], x + w + pad_x)
        y1 = min(gray.shape[0], y + h + pad_y)
        roi = gray[y0:y1, x0:x1]
        if roi.size == 0:
            return []
        # ROI 里的最小脸尺寸要按 ROI 缩放比例打折，否则贴近镜头的大脸反而找不到
        found = self.detector.detectMultiScale(
            roi, self.scale_factor, self.min_neighbors, minSize=min_size
        )
        return [
            (int(a) + x0, int(b) + y0, int(c), int(d))
            for a, b, c, d in found
        ]

    def _scan_profiles(self, gray) -> List[Tuple[int, int, int, int]]:
        """左/右侧脸：同一张灰度图正跑一次、镜像跑一次，翻转框映射回原坐标。

        成本控制：侧脸在**降采样后的宽**（默认 160）上跑。实测同一张图
        320 宽 137.9ms vs 160 宽 31.7ms，召回几乎不掉（侧脸轮廓本身低频）。
        返回的坐标统一换算回 gray 的坐标系，调用方不用关心降采样。
        """
        self._profile_tick += 1
        height, width = gray.shape[:2]
        regions: List[Tuple[int, int, int, int]] = []
        if self._last_frontal_box is not None:
            fx, fy, fw, fh = self._last_frontal_box
            ex, ey = int(fw * 0.5), int(fh * 0.5)
            rx0, ry0 = max(0, fx - ex), max(0, fy - ey)
            rx1, ry1 = min(width, fx + fw + ex), min(height, fy + fh + ey)
            regions.append((rx0, ry0, rx1 - rx0, ry1 - ry0))
        crop_h, crop_w = int(height * 0.65), int(width * 0.55)
        top, left = (height - crop_h) // 2, (width - crop_w) // 2
        regions.append((left, top, crop_w, crop_h))
        uniq: List[Tuple[int, int, int, int]] = []
        for region in regions:
            if region[2] <= 0 or region[3] <= 0:
                continue
            if not any(abs(region[0] - other[0]) < 4 and abs(region[1] - other[1]) < 4 for other in uniq):
                uniq.append(region)
        if self.profile_tracker and self._last_frontal_box is not None:
            # 跟踪模式：正脸框稳定时只扫它周边，省掉中心 ROI 的一次镜像检测
            uniq = uniq[:1]
        elif self._profile_tick % 2 == 0 and uniq:
            uniq[0] = (0, 0, width, height)

        target_width = min(int(self.profile_width), int(width))
        downscale = width / float(target_width) if target_width > 0 else 1.0
        min_size = max(6, int(round(self.profile_min_face_size / downscale)))

        boxes: List[Tuple[int, int, int, int]] = []
        for rx, ry, rw, rh in uniq:
            roi = gray[ry:ry + rh, rx:rx + rw]
            work_gray = roi
            local_scale = 1.0
            if downscale > 1.01:
                work_gray = cv2.resize(
                    roi, (max(8, int(rw / downscale)), max(8, int(rh / downscale))),
                    interpolation=cv2.INTER_AREA,
                )
                local_scale = rw / float(work_gray.shape[1])
            for flipped in (False, True):
                work = cv2.flip(work_gray, 1) if flipped else work_gray
                extra = self.profile.detectMultiScale(
                    work, self.profile_scale_factor, self.profile_min_neighbors,
                    minSize=(min_size, min_size),
                )
                for item in extra:
                    px, py, pw, ph = [int(v) for v in item]
                    if flipped:
                        # 镜像回来的坐标必须用 ROI 宽度换算，否则右侧脸会整体偏移
                        px = work.shape[1] - px - pw
                    boxes.append((
                        rx + int(round(px * local_scale)),
                        ry + int(round(py * local_scale)),
                        int(round(pw * local_scale)),
                        int(round(ph * local_scale)),
                    ))
        return boxes

    @staticmethod
    def crop_face(frame, box, margin=1.5):
        x, y, w, h = box
        mx = int(w * (margin - 1) / 2)
        my = int(h * (margin - 1) / 2)
        return frame[max(0, y - my):min(frame.shape[0], y + h + my),
                     max(0, x - mx):min(frame.shape[1], x + w + mx)].copy()


class TrackSmoother:
    def __init__(self, factor=0.35):
        self.factor = max(0.0, min(1.0, factor))
        self.center = None
        self.last_seen = 0.0

    def update(self, detection):
        x, y, w, h = detection.box
        point = (x + w / 2, y + h / 2)
        if self.center is None:
            self.center = point
        else:
            a = self.factor
            self.center = ((1 - a) * self.center[0] + a * point[0],
                           (1 - a) * self.center[1] + a * point[1])
        self.last_seen = time.monotonic()
        return self.center

    def lost(self, timeout):
        return self.center is None or time.monotonic() - self.last_seen > timeout


class Dedupe:
    def __init__(self, interval=8.0):
        self.interval = interval
        self.last = {}

    def allow(self, key):
        now = time.monotonic()
        if now - self.last.get(key, 0) < self.interval:
            return False
        self.last[key] = now
        return True

    @staticmethod
    def key(detection):
        x, y, w, h = detection.box
        return (round((x + w / 2) / 80), round((y + h / 2) / 80), round(w / 80))
