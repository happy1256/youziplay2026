"""页面基类 + 预览渲染器（铺满面板 + 叠人脸框）。

解决的两个现象：
1) 预览"画面很小、四周一大圈黑边"：旧语义是"等比塞进 320x180 的上限"，
   640x480 的图只画了 240x180；现在按**面板实际尺寸**渲染（面板比例跟随相机），
   默认 fill 模式裁边铺满，不再有大块黑边。
2) 识别时没有方框：渲染器接受检测结果（FaceEntry），在缩放后的图上画框画名字；
   检测由后台线程统一做（见 app/services/vision.py），界面只读缓存。
性能约束（实测）：复用同一个 PhotoImage + paste 才 3~8ms/帧，每帧新建要 37.8ms；
Tk 的 copy -zoom 要 20ms，所以绝不用 zoom 放大显示，宁可把渲染尺寸压到预算内。
"""
from __future__ import annotations

import base64
import math
import threading
import time
import tkinter as tk
from copy import copy
from dataclasses import dataclass
from tkinter import ttk
from typing import Optional, Sequence, Tuple

from app.services.vision import FaceEntry, draw_detections

try:  # 没装 Pillow 时走 PNG 退路
    from PIL import Image, ImageTk
except Exception:  # pragma: no cover
    Image = None
    ImageTk = None

try:
    import cv2
except Exception:  # pragma: no cover
    cv2 = None

try:
    import numpy as np
except Exception:  # pragma: no cover
    np = None


@dataclass
class ComposePlan:
    """把原图映射到面板的一次计算（纯函数产出，便于单测）。"""

    target: Tuple[int, int]          # 输出图像尺寸
    source: Tuple[int, int, int, int]  # 从原图裁剪的区域 (x, y, w, h)
    mode: str                        # fill / fit / stretch

    def map_box(self, box) -> Tuple[int, int, int, int]:
        sx, sy, sw, sh = self.source
        scale_x = self.target[0] / float(sw)
        scale_y = self.target[1] / float(sh)
        x, y, w, h = box
        return (
            int(round((x - sx) * scale_x)),
            int(round((y - sy) * scale_y)),
            max(1, int(round(w * scale_x))),
            max(1, int(round(h * scale_y))),
        )

    def map_entries(self, entries: Sequence[FaceEntry]):
        mapped = []
        for entry in entries:
            snapshot=copy(entry);snapshot.box=self.map_box(entry.box)
            mapped.append(snapshot)
        return mapped


def plan_compose(
    source_w: int,
    source_h: int,
    panel_w: int,
    panel_h: int,
    fit: str = "fill",
    budget_pixels: int = 260000,
    max_size: Tuple[int, int] = (640, 480),
) -> ComposePlan:
    """算出"输出多大、从原图哪块裁"。

    - fill   ：先按面板比例裁掉多余边，再缩放到面板尺寸（无黑边，轻微裁切）
    - fit    ：整图等比缩进面板（可能留边）
    - stretch：直接拉伸到面板尺寸（会变形）
    面板尺寸再按 max_size 与 budget_pixels 上限缩小，避免 VNC 上传量过大。
    """
    if source_w <= 0 or source_h <= 0:
        source_w, source_h = 4, 3
    if panel_w <= 8 or panel_h <= 8:  # 面板还没布局出来时用上限尺寸
        panel_w, panel_h = max_size
    scale = min(1.0, max_size[0] / float(panel_w), max_size[1] / float(panel_h))
    target_w, target_h = max(16, int(panel_w * scale)), max(16, int(panel_h * scale))
    if target_w * target_h > budget_pixels:
        shrink = math.sqrt(budget_pixels / float(target_w * target_h))
        target_w, target_h = max(16, int(target_w * shrink)), max(16, int(target_h * shrink))

    mode = fit if fit in ("fill", "fit", "stretch") else "fill"
    if mode == "stretch":
        return ComposePlan((target_w, target_h), (0, 0, source_w, source_h), mode)

    source_aspect = source_w / float(source_h)
    target_aspect = target_w / float(target_h)
    if mode == "fill":
        if source_aspect > target_aspect:
            crop_h = source_h
            crop_w = max(1, int(round(source_h * target_aspect)))
        else:
            crop_w = source_w
            crop_h = max(1, int(round(source_w / target_aspect)))
        return ComposePlan(
            (target_w, target_h),
            ((source_w - crop_w) // 2, (source_h - crop_h) // 2, crop_w, crop_h),
            mode,
        )

    # fit：整图等比缩进 (target_w, target_h) 的框里
    if source_aspect > target_aspect:
        fitted_w, fitted_h = target_w, max(16, int(round(target_w / source_aspect)))
    else:
        fitted_h, fitted_w = target_h, max(16, int(round(target_h * source_aspect)))
    return ComposePlan((fitted_w, fitted_h), (0, 0, source_w, source_h), mode)


class PreviewRenderer:
    """把摄像头帧画到 tk.Label 上：面板尺寸渲染 + 复用 PhotoImage + 叠框。"""

    def __init__(self, label, ui_config, background=(16, 20, 24)) -> None:
        self.label = label
        self.cfg = ui_config
        self.background = background
        self.photo = None
        self.mode = "none"
        self.last_cost_ms = 0.0
        self.frames = 0
        self.last_plan: Optional[ComposePlan] = None
        self._photo_size = None
        self._last_frame = None
        self._last_entries = []
        self._last_png_at = 0.0
        self._panel = (0, 0)
        self._render_lock = threading.Lock()
        self._render_event = threading.Event()
        self._render_stop = threading.Event()
        self._render_thread = None
        self._pending = None
        self._prepared = None
        self._submitted_frame = None
        self.dropped = 0

    # ---------- 面板 ----------
    def set_panel(self, width: int, height: int) -> None:
        """页面在 <Configure> 里调用：面板尺寸变了要重新规划输出尺寸。"""
        self._panel = (max(1, int(width)), max(1, int(height)))

    # ---------- 对外 ----------
    def render(self, frame, entries: Optional[Sequence[FaceEntry]] = None, tracking_info=None) -> bool:
        if frame is None or cv2 is None or np is None:
            return False
        # PNG 退路每帧要 25~60ms（编码+解码+上传），必须限流，否则又会把界面拖死
        if self.mode == "PNG" and (time.monotonic() - self._last_png_at) < 0.2:
            return False
        self._ensure_worker()
        if frame is not self._submitted_frame:
            with self._render_lock:
                if self._pending is not None:
                    self.dropped += 1
                self._pending = (frame, list(entries or ()), dict(tracking_info or {}))
                self._submitted_frame = frame
            self._render_event.set()
        with self._render_lock:
            prepared = self._prepared
            self._prepared = None
        if prepared is None:
            return False
        picture, plan, source_frame, compose_ms, source_entries = prepared
        started = time.perf_counter()
        try:
            ok = self._blit(picture)
        except Exception:
            return False
        self.last_cost_ms = compose_ms + (time.perf_counter() - started) * 1000.0
        if ok:
            self._last_frame=source_frame;self._last_entries=source_entries;self.last_plan=plan
            self.frames += 1
        return ok

    def _ensure_worker(self) -> None:
        if self._render_thread and self._render_thread.is_alive():
            return
        self._render_stop.clear()
        self._render_thread = threading.Thread(
            target=self._render_loop, name="preview-compose", daemon=True
        )
        self._render_thread.start()

    def _render_loop(self) -> None:
        while not self._render_stop.is_set():
            if not self._render_event.wait(0.2):
                continue
            while not self._render_stop.is_set():
                with self._render_lock:
                    pending = self._pending
                    self._pending = None
                    if pending is None:
                        self._render_event.clear()
                        break
                frame, entries, tracking_info = pending
                started = time.perf_counter()
                try:
                    picture, plan = self._compose(frame, entries, tracking_info)
                except Exception:
                    continue
                prepared = (picture, plan, frame, (time.perf_counter() - started) * 1000.0,list(entries))
                with self._render_lock:
                    if self._prepared is not None:
                        self.dropped += 1
                    self._prepared = prepared

    def _compose(self, frame, entries, tracking_info):
        picture, plan = self._compose_bgr(frame, entries, tracking_info)
        return cv2.cvtColor(picture, cv2.COLOR_BGR2RGB), plan

    def _compose_bgr(self, frame, entries, tracking_info):
        """CPU/OpenCV composition runs off the Tk thread on a latest-only slot."""
        height, width = frame.shape[:2]
        plan = plan_compose(
            width,
            height,
            self._panel[0],
            self._panel[1],
            fit=getattr(self.cfg, "preview_fit", "fill"),
            budget_pixels=getattr(self.cfg, "preview_budget_pixels", 260000),
            max_size=(self.cfg.preview_max_width, self.cfg.preview_max_height),
        )
        x, y, w, h = plan.source
        cropped = frame[y:y + h, x:x + w]
        target_w, target_h = plan.target
        scale = min(target_w / float(w), target_h / float(h))
        interpolation = cv2.INTER_AREA if scale < 0.75 else cv2.INTER_LINEAR
        picture = cv2.resize(cropped, (target_w, target_h), interpolation=interpolation)
        if entries and getattr(self.cfg, "show_boxes", True):
            picture = draw_detections(
                picture,
                plan.map_entries(entries),
                show_names=bool(getattr(self.cfg, "show_names", True)),
                only_largest=bool(getattr(self.cfg, "only_largest_face", False)),
            )
        if tracking_info:
            target_x, target_y = tracking_info.get("target_point", (0.5, 0.5))
            px = int(round((target_x * width - x) * target_w / float(w)))
            py = int(round((target_y * height - y) * target_h / float(h)))
            cv2.drawMarker(picture, (px, py), (0, 215, 255), cv2.MARKER_CROSS, 24, 2)
            face_center = tracking_info.get("face_center")
            if face_center:
                fx = int(round((face_center[0] * width - x) * target_w / float(w)))
                fy = int(round((face_center[1] * height - y) * target_h / float(h)))
                cv2.circle(picture, (fx, fy), 7, (0, 255, 0), 2)
                cv2.line(picture, (px, py), (fx, fy), (0, 180, 255), 1)
        return picture, plan

    def clear(self) -> None:
        self.photo = None
        self._photo_size = None
        self._last_frame = None
        self._last_entries = []
        self._submitted_frame = None
        with self._render_lock:
            self._pending = None
            self._prepared = None
        try:
            self.label.configure(image="", text="")
        except Exception:
            pass

    def release(self) -> None:
        """页面隐藏时调用：释放 Tk 图像，避免切页后还在渲染/占内存。"""
        self.clear()

    def unavailable_reason(self) -> str:
        """真正画不出来的原因（空串 = 可以画）。"""
        if cv2 is None:
            return "未安装 OpenCV（pip install opencv-python）"
        if np is None:
            return "未安装 numpy"
        return ""

    def fallback_note(self) -> str:
        if self.mode == "PNG":
            return "未安装 Pillow，已用 PNG 退路渲染（较慢，建议 pip install Pillow）"
        return ""

    # ---------- 内部 ----------
    def _blit(self, picture) -> bool:
        if Image is not None and ImageTk is not None:
            # picture is already RGB; color conversion was done by the latest-
            # only composition worker, outside Tk.
            image = Image.fromarray(picture)
            size = image.size
            if self.photo is None or self._photo_size != size:
                self.photo = ImageTk.PhotoImage(image)
                self._photo_size = size
                self.label.configure(image=self.photo, text="")
                self.mode = "PIL"
            else:
                self.photo.paste(image)  # 只更新像素，不重建 Tk 图像（37.8ms -> 4ms）
            return True
        ok, buffer = cv2.imencode(".png", cv2.cvtColor(picture, cv2.COLOR_RGB2BGR))
        if not ok:
            return False
        payload = base64.b64encode(buffer.tobytes()).decode("ascii")
        self._last_png_at = time.monotonic()
        self.photo = tk.PhotoImage(data=payload)
        self.label.configure(image=self.photo, text="")
        self.mode = "PNG"
        return True


class Page(ttk.Frame):
    title = "页面"

    def __init__(self, master, app) -> None:
        super().__init__(master, padding=12)
        self.app = app
        self._tick_id = None
        self._tick_interval = 0
        self._tick_fn = None
        self._next_tick_at = None

    def on_show(self) -> None:
        pass

    def on_hide(self) -> None:
        self.stop_tick()

    def start_tick(self, interval_ms: int, fn) -> None:
        self.stop_tick()
        self._tick_interval = max(16, int(interval_ms))
        self._tick_fn = fn
        self._next_tick_at = time.monotonic() + self._tick_interval / 1000.0
        self._tick_id = self.after(self._tick_interval, self._tick)

    def set_tick_interval(self, interval_ms: int) -> None:
        self._tick_interval = max(16, int(interval_ms))

    def stop_tick(self) -> None:
        if self._tick_id is not None:
            try:
                self.after_cancel(self._tick_id)
            except Exception:
                pass
        self._tick_id = None
        self._tick_fn = None
        self._next_tick_at = None

    def _tick(self) -> None:
        self._tick_id = None
        try:
            if self._tick_fn is not None:
                self._tick_fn()
        except Exception:
            self.app.report_exception("%s 刷新失败" % self.title)
        finally:
            if self._tick_fn is not None and self.winfo_exists():
                now = time.monotonic()
                period = self._tick_interval / 1000.0
                deadline = self._next_tick_at or (now + period)
                if deadline <= now:
                    deadline += (int((now - deadline) / period) + 1) * period
                self._next_tick_at = deadline
                # Never enter a 1ms catch-up loop after an expensive frame.
                delay = max(8, int((deadline - now) * 1000.0))
                self._tick_id = self.after(delay, self._tick)

    def card(self, parent, title: str):
        return ttk.LabelFrame(parent, text=title, padding=8)

    def button_row(self, parent, items):
        row = ttk.Frame(parent)
        for index, (text, command) in enumerate(items):
            ttk.Button(row, text=text, command=command, width=12).grid(
                row=0, column=index, padx=4, pady=4, sticky="ew"
            )
            row.columnconfigure(index, weight=1)
        return row
