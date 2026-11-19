"""摄像头采集服务：单读线程 + 最新帧槽 + 掉线自愈（stale → 硬复位 → 重开）。

解决的现象：
1) 2026-10-22 21:05:54 摄像头被 USB 重新枚举，旧 VideoCapture 句柄卡在
   `select() timeout`（每次 8~10 秒），程序只会"重开"不会"硬复位"，
   预览定格在最后一帧，状态栏还显示 online；
2) 同一时间"摄像头连续读帧失败，准备重开"每 8~9 秒刷一次日志，把界面日志冲掉。

现在的策略：
- idle → opening → online → stale → reopening → error 六态，**只有状态变化才写日志**；
- 超过 stale_after_ms 没有新帧，或连续读失败 fail_before_reset 次 → 硬复位
  （release → 丢弃对象 → 等 0.5s → 重新 VideoCapture）；
- 打开失败按 reopen_backoff_min..max 退避重试，超过 max_reopen_failures 次进入 error
  并降低为定时重试；USB 设备重新枚举后自动恢复；
- 给 V4L2 设置读超时（CAP_PROP_READ_TIMEOUT_MSEC），避免 read() 卡 10 秒。
"""
from __future__ import annotations

import threading
import time
from typing import Optional

from core.config import CameraConfig

try:  # 没装 OpenCV 时也要能进设置页把路径改对
    import cv2  # type: ignore
except Exception:  # pragma: no cover
    cv2 = None  # type: ignore

STATE_IDLE = "idle"
STATE_OPENING = "opening"
STATE_ONLINE = "online"
STATE_STALE = "stale"
STATE_REOPENING = "reopening"
STATE_ERROR = "error"

STATE_TEXT = {
    STATE_IDLE: "未打开",
    STATE_OPENING: "打开中",
    STATE_ONLINE: "在线",
    STATE_STALE: "画面停滞",
    STATE_REOPENING: "重连中",
    STATE_ERROR: "掉线（后台持续重试）",
}


class CameraService:
    def __init__(self, cfg: CameraConfig, on_state=None, on_error=None) -> None:
        self.cfg = cfg
        self._on_state = on_state or (lambda state: None)
        self._on_error = on_error or (lambda message: None)
        self._lock = threading.Lock()
        self._frame = None
        self._stamp = 0.0
        self._stop = threading.Event()
        self._manual = threading.Event()  # 兼容旧调用；重开按钮会清掉退避并立即再试
        self._thread: Optional[threading.Thread] = None
        self._capture = None
        self._state = STATE_IDLE
        self._consecutive_failures = 0
        self._open_failures = 0
        self._backoff = cfg.reopen_backoff_min
        self._last_error = ""
        self.capture_info: dict = {}
        self.frames = 0
        self.errors = 0
        self.reopens = 0
        self.fps = 0.0

    # ---------- 生命周期 ----------
    def start(self) -> bool:
        if cv2 is None:
            self._set_state(STATE_ERROR)
            self._on_error("未安装 OpenCV：pip install opencv-python")
            return False
        if self._thread and self._thread.is_alive():
            return True
        self._stop.clear()
        self._manual.clear()
        self._thread = threading.Thread(target=self._run, name="camera", daemon=True)
        self._thread.start()
        return True

    def stop(self) -> None:
        self._stop.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=3.0)
        self._thread = None
        self._release()
        self._set_state(STATE_IDLE)

    def restart(self) -> None:
        self.stop()
        self.start()

    def reopen(self) -> None:
        """界面上的"重开摄像头"：清掉错误计数并立刻再试一次。"""
        self._open_failures = 0
        self._consecutive_failures = 0
        self._backoff = self.cfg.reopen_backoff_min
        self._manual.clear()
        self._release()
        if not (self._thread and self._thread.is_alive()):
            self.start()

    @property
    def state(self) -> str:
        return self._state

    def state_text(self) -> str:
        return STATE_TEXT.get(self._state, self._state)

    def _set_state(self, state: str) -> None:
        if state != self._state:
            self._state = state
            try:
                self._on_state(state)
            except Exception:
                pass

    # ---------- 读帧 ----------
    def _open(self) -> bool:
        self._set_state(STATE_OPENING)
        backend = cv2.CAP_V4L2 if self.cfg.backend == "v4l2" else cv2.CAP_ANY
        try:
            configured = str(getattr(self.cfg, "device", "") or "").strip()
            source = configured if configured else self.cfg.index
            capture = cv2.VideoCapture(source, backend)
        except Exception as exc:
            self._last_error = str(exc)
            return False
        if capture is None or not capture.isOpened():
            try:
                if capture is not None:
                    capture.release()
            except Exception:
                pass
            self._last_error = "无法打开 %s" % (
                source if isinstance(source, str) else "/dev/video%d" % source
            )
            return False
        # 属性逐项设置，失败不致命；BUFFERSIZE 在部分 UVC 驱动上会 EBUSY，这里单独 try
        settings = [
            (getattr(cv2, "CAP_PROP_FRAME_WIDTH", None), self.cfg.width),
            (getattr(cv2, "CAP_PROP_FRAME_HEIGHT", None), self.cfg.height),
            (getattr(cv2, "CAP_PROP_READ_TIMEOUT_MSEC", None), self.cfg.read_timeout_ms),
        ]
        # 像素格式必须先设：这台 UVC 摄像头（v4l2-ctl 实测）YUYV 在 720p 只给 10fps、
        # 1080p 只有 5fps，而 MJPG 在全部分辨率都是 30fps。配置留空就不动。
        if self.cfg.fourcc and len(self.cfg.fourcc) == 4:
            prop = getattr(cv2, "CAP_PROP_FOURCC", None)
            encoder = getattr(cv2, "VideoWriter_fourcc", None)
            if prop is not None and encoder is not None:
                try:
                    settings.insert(0, (prop, encoder(*self.cfg.fourcc)))
                except Exception:
                    pass
        for prop, value in settings:
            if prop is None:
                continue
            try:
                capture.set(prop, value)
            except Exception:
                pass
        # 队首只留 1 帧：读帧永远拿最新画面，不会因为解码慢而积压成"延迟 2 秒"
        try:
            capture.set(getattr(cv2, "CAP_PROP_BUFFERSIZE", 38), 1)
        except Exception:
            pass
        # FPS 必须在 FOURCC/分辨率之后设，否则驱动会把请求过滤掉
        try:
            capture.set(getattr(cv2, "CAP_PROP_FPS", 5), self.cfg.fps)
        except Exception:
            pass
        self.capture_info = self._describe(capture)
        self.capture_info["device"] = str(source)
        self._capture = capture
        self.reopens += 1
        self._set_state(STATE_ONLINE)
        return True

    @staticmethod
    def _describe(capture) -> dict:
        """读回驱动实际生效的参数（配置要 60fps 但驱动只给 30 时要能看见）。"""
        info = {}
        try:
            info["width"] = int(capture.get(getattr(cv2, "CAP_PROP_FRAME_WIDTH", 3)))
            info["height"] = int(capture.get(getattr(cv2, "CAP_PROP_FRAME_HEIGHT", 4)))
            info["fps"] = round(float(capture.get(getattr(cv2, "CAP_PROP_FPS", 5))), 1)
            code = int(capture.get(getattr(cv2, "CAP_PROP_FOURCC", 6)))
            info["fourcc"] = "".join(chr((code >> (8 * index)) & 0xFF) for index in range(4))
        except Exception:
            pass
        return info

    def _release(self) -> None:
        if self._capture is not None:
            try:
                self._capture.release()
            except Exception:
                pass
            self._capture = None

    def _hard_reset(self, reason: str) -> None:
        """句柄卡死时的硬复位：release → 丢弃 → 等一拍 → 重新打开。"""
        self._set_state(STATE_STALE)
        self._last_error = reason
        self._on_error("摄像头%s，正在硬复位" % reason)
        self._release()
        # 设备掉线时不能继续展示最后一帧，否则用户会误以为画面仍然实时。
        with self._lock:
            self._frame = None
            self._stamp = 0.0
        self._consecutive_failures = 0
        self._stop.wait(0.5)
        self._set_state(STATE_REOPENING)

    def _run(self) -> None:
        last_stamp = 0.0
        while not self._stop.is_set():
            if self._capture is None:
                if not self._open():
                    self._open_failures += 1
                    self.errors += 1
                    if self._open_failures == self.cfg.max_reopen_failures:
                        self._on_error(
                            "摄像头连续 %d 次打开失败，将每 %.1f 秒继续自动重试：%s"
                            % (self._open_failures, self.cfg.reopen_backoff_max, self._last_error)
                        )
                    if self._open_failures >= self.cfg.max_reopen_failures:
                        self._set_state(STATE_ERROR)
                    else:
                        self._set_state(STATE_REOPENING)
                    self._stop.wait(self._backoff)
                    self._backoff = min(self.cfg.reopen_backoff_max, self._backoff * 2)
                    continue
                self._open_failures = 0
                self._backoff = self.cfg.reopen_backoff_min
                self._last_error = ""
                continue
            try:
                ok, frame = self._capture.read()
            except Exception as exc:
                ok, frame = False, None
                self._last_error = str(exc)
            now = time.monotonic()
            if not ok or frame is None:
                self.errors += 1
                self._consecutive_failures += 1
                stalled = bool(self._stamp) and (now - self._stamp) > self.cfg.stale_after_ms / 1000.0
                if self._consecutive_failures >= self.cfg.fail_before_reset or stalled:
                    self._hard_reset("连续读帧失败" if not stalled else "画面停滞超时")
                else:
                    self._stop.wait(0.05)
                continue
            self._consecutive_failures = 0
            with self._lock:
                self._frame = frame
                self._stamp = now
            self.frames += 1
            if last_stamp:
                delta = now - last_stamp
                if delta > 0:
                    self.fps = 0.8 * self.fps + 0.2 * (1.0 / delta)
            last_stamp = now
            if self._state != STATE_ONLINE:
                self._set_state(STATE_ONLINE)
        self._release()

    # ---------- 取帧 ----------
    def latest(self):
        with self._lock:
            return self._frame

    # One atomic exposure identifier for face and safety temporal confirmation.
    def latest_sample(self):
        with self._lock:
            age = time.monotonic() - self._stamp if self._stamp else float("inf")
            return self._frame, age, self._stamp

    def latest_with_age(self):
        with self._lock:
            return self._frame, (time.monotonic() - self._stamp if self._stamp else float("inf"))

    def age(self) -> float:
        with self._lock:
            return time.monotonic() - self._stamp if self._stamp else float("inf")

    def stats(self) -> dict:
        return {
            "state": self._state,
            "state_text": self.state_text(),
            "frames": self.frames,
            "errors": self.errors,
            "reopens": self.reopens,
            "fps": round(self.fps, 1),
            "last_error": self._last_error,
            "capture": dict(self.capture_info),
            "requested_fps": self.cfg.fps,
        }
