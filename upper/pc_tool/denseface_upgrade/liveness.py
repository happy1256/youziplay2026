"""Lightweight blink interaction over existing MediaPipe pixel landmarks.

EAR follows Soukupova/Cech (2016). The open/calibrate/close/reopen interaction
also has public MIT examples (see docs/blink-interaction-sources.md). This is
an independently implemented enrollment aid, not presentation-attack detection.
No model, camera, identity matching, database or GUI is initialized here.
"""
from dataclasses import dataclass
import math
import time


# Six contour points in order: corners, two upper and two lower eyelid points.
# Coordinates must be pixels, not normalized x/y on a non-square frame.
LEFT_EYE = (33, 160, 158, 133, 153, 144)
RIGHT_EYE = (362, 385, 387, 263, 373, 380)


def eye_aspect_ratio(points, indices):
    """EAR = (||p2-p6|| + ||p3-p5||) / (2 ||p1-p4||)."""
    eye = [(float(points[i][0]), float(points[i][1])) for i in indices]
    if not all(math.isfinite(value) for point in eye for value in point):
        raise ValueError('眼部关键点无效')
    width = math.dist(eye[0], eye[3])
    if width <= 1e-6:
        raise ValueError('眼部关键点重合')
    ratio = (math.dist(eye[1], eye[5]) + math.dist(eye[2], eye[4])) / (2.0 * width)
    return ratio, width


@dataclass(frozen=True)
class BlinkConfig:
    timeout_seconds: float = 15.0
    max_age_ms: float = 300.0
    max_gap_seconds: float = 0.4
    calibration_seconds: float = 0.65
    calibration_frames: int = 5
    min_eye_span_px: float = 16.0
    min_open_ear: float = 0.16
    close_ratio: float = 0.62
    reopen_ratio: float = 0.82
    min_closed_seconds: float = 0.06
    max_closed_seconds: float = 0.9
    reopen_frames: int = 2


@dataclass(frozen=True)
class BlinkStatus:
    stage: str
    message: str
    passed: bool = False
    left_ear: float = 0.0
    right_ear: float = 0.0


class BlinkChallenge:
    """Fresh-exposure state machine, bound to one continuous face track.

    Box/landmark continuity prevents carrying a partial blink across an obvious
    person switch; it is not an identity proof. Enrollment additionally compares
    its later clean samples with the post-blink SFace reference.
    """
    def __init__(self, config=None, started_at=None):
        self.config = config or BlinkConfig()
        self.started_at = time.monotonic() if started_at is None else float(started_at)
        self.last_exposure = None
        self.last_source_at = None
        self.sample = None
        self.resets = 0
        self._restart('请正对镜头，先睁眼保持片刻')

    def _restart(self, message):
        self.stage = 'calibrating'
        self.baseline = None
        self._calibration = []
        self._anchor_box = None
        self._anchor_geometry = None
        self._closed_at = None
        self._reopened_at = None
        self._reopened_frames = 0
        self.sample = None
        self.status = BlinkStatus(self.stage, message)
        self.resets += 1

    def _status(self, message, left=0.0, right=0.0):
        self.status = BlinkStatus(self.stage, message, self.stage == 'passed', left, right)
        return self.status

    @staticmethod
    def _geometry(points, box):
        x, y, w, h = box
        return ((float(points[1][0]) - x) / w,
                (float(points[1][1]) - y) / h,
                math.dist(points[33][:2], points[263][:2]) / w,
                math.dist(points[61][:2], points[291][:2]) / w)

    def _continuous(self, box, geometry):
        if self._anchor_box is None:
            return True
        x, y, w, h = box
        ax, ay, aw, ah = self._anchor_box
        motion = math.hypot(x + w / 2 - ax - aw / 2, y + h / 2 - ay - ah / 2)
        return (motion <= .45 * max(aw, ah) and .65 <= w / aw <= 1.5
                and .65 <= h / ah <= 1.5
                and math.dist(geometry, self._anchor_geometry) <= .20)

    def update(self, samples, exposure_id, age_ms, now=None):
        now = time.monotonic() if now is None else float(now)
        if now - self.started_at >= self.config.timeout_seconds:
            self.stage = 'timeout'
            return self._status('眨眼检查超时：请靠近镜头、保持单人入镜后重试')
        if self.stage == 'passed':
            return self.status
        if (exposure_id is None or not math.isfinite(age_ms)
                or not 0 <= age_ms <= self.config.max_age_ms):
            self._restart('等待新鲜人脸画面，请保持镜头稳定')
            return self.status
        if exposure_id == self.last_exposure:
            return self.status
        source_at = now - age_ms / 1000.0
        if self.last_source_at is not None and source_at <= self.last_source_at:
            return self.status
        self.last_exposure = exposure_id
        if self.last_source_at is not None and source_at - self.last_source_at > self.config.max_gap_seconds:
            self._restart('画面有间断，请重新睁眼保持片刻')
        self.last_source_at = source_at
        if len(samples) != 1:
            self._restart('请保持单人入镜，重新睁眼保持片刻')
            return self.status
        sample = samples[0]
        quality = getattr(sample, 'quality', None)
        quality_ok = quality.get('ok', False) if hasattr(quality, 'get') else getattr(quality, 'ok', False)
        if not quality_ok:
            self._restart('请正对镜头、保持清晰和均匀光线')
            return self.status
        try:
            points = sample.landmarks
            if len(points) < 468:
                raise ValueError('缺少眼部关键点')
            box = tuple(map(float, sample.box))
            if len(box) != 4 or min(box[2:]) <= 0 or not all(math.isfinite(v) for v in box):
                raise ValueError('人脸框无效')
            left, left_width = eye_aspect_ratio(points, LEFT_EYE)
            right, right_width = eye_aspect_ratio(points, RIGHT_EYE)
            geometry = self._geometry(points, box)
            if min(left_width, right_width) < self.config.min_eye_span_px:
                self._restart('眼部像素不足：请靠近镜头后再做眨眼检查')
                return self.status
            if not (0 <= left <= .65 and 0 <= right <= .65):
                raise ValueError('眼部关键点不稳定')
        except (AttributeError, IndexError, TypeError, ValueError):
            self._restart('眼部关键点不稳定，请正对镜头')
            return self.status
        if not self._continuous(box, geometry):
            self._restart('人脸位置或轮廓变化较大，请重新睁眼保持片刻')
        self._anchor_box, self._anchor_geometry = box, geometry
        cfg = self.config
        if self.stage == 'calibrating':
            if min(left, right) < cfg.min_open_ear or max(left, right) > 1.8 * min(left, right):
                self._calibration.clear()
                return self._status('请先自然睁开双眼，保持正对镜头', left, right)
            self._calibration.append((source_at, left, right))
            if (len(self._calibration) >= cfg.calibration_frames
                    and source_at - self._calibration[0][0] >= cfg.calibration_seconds):
                count = len(self._calibration)
                # Upper quartile tolerates a brief partial eyelid movement while
                # calibrating; independent baselines accommodate eye asymmetry.
                self.baseline = tuple(sorted(row[i] for row in self._calibration)[int((count - 1) * .75)]
                                      for i in (1, 2))
                self.stage = 'open'
                return self._status('请双眼眨一下，再睁开（可稍慢一些）', left, right)
            return self._status('正在校准睁眼状态，请保持片刻', left, right)
        closed = left < self.baseline[0] * cfg.close_ratio and right < self.baseline[1] * cfg.close_ratio
        opened = left >= self.baseline[0] * cfg.reopen_ratio and right >= self.baseline[1] * cfg.reopen_ratio
        if self.stage == 'rearm':
            if opened:
                self.stage = 'open'
            return self._status('请睁开双眼后，再完整眨眼一次', left, right)
        if self.stage == 'open':
            if closed:
                self._closed_at = source_at
                self.stage = 'closed'
            return self._status('请双眼眨一下，再睁开（可稍慢一些）', left, right)
        if source_at - self._closed_at > cfg.max_closed_seconds:
            self.stage = 'rearm'
            return self._status('闭眼时间较长，请先睁眼再重试', left, right)
        if opened:
            if source_at - self._closed_at < cfg.min_closed_seconds:
                self.stage = 'open'
            else:
                if self._reopened_at is None:
                    self._reopened_at = source_at
                self._reopened_frames += 1
                if self._reopened_frames >= cfg.reopen_frames:
                    self.stage = 'passed'
                    self.sample = sample
                    return self._status('眨眼检查通过，开始采集清晰人脸照片', left, right)
        else:
            self._reopened_frames = 0
            self._reopened_at = None
        return self._status('已检测到闭眼，请睁开双眼', left, right)
