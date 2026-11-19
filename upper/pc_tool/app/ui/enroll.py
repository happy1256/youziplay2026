"""住户采集页：实时画面（铺满 + 人脸框 + 引导语）+ 5 帧采样入库。

采集与推理全在工作线程里跑，界面线程只通过 app.post() 回填进度。
"""
from __future__ import annotations

import threading
import tkinter as tk
from tkinter import messagebox, ttk

from app.services.enroll import (ENROLL_FRAMES, EnrollmentCancelled, capture_dense_frames,
                                 capture_frames, check_blink, enroll_owner)

from .base import Page, PreviewRenderer

# 界面只允许这两个值；历史库里的 'nan'/'1'/'' 一律显示成未填写
GENDER_CHOICES = ("男", "女")
GENDER_ALIASES = {"m": "男", "male": "男", "man": "男", "1": "男", "男": "男",
                  "f": "女", "female": "女", "woman": "女", "2": "女", "女": "女"}


def normalize_gender(value) -> str:
    # 把任意来源的性别值规整成 男 / 女 / 空串（nan、None、1、2 都能吃掉）
    text = str(value or "").strip().lower()
    if text in ("nan", "none", "null", "undefined", "-"):
        return ""
    return GENDER_ALIASES.get(text, "")


class EnrollPage(Page):
    title = "住户采集"

    def __init__(self, master, app) -> None:
        super().__init__(master, app)
        self._busy = False
        self._enroll_stop = threading.Event()
        self._guidance = None
        self._fallback_notice = False

        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)

        form = ttk.LabelFrame(self, text="住户信息", padding=10)
        form.grid(row=0, column=0, sticky="ew")
        self.owner_var = ttk.Entry(form, width=22)
        self.name_var = ttk.Entry(form, width=16)
        # 性别用下拉选择：之前是自由输入，库里被写进了 'nan'/'1' 这类脏值
        self.gender_var = ttk.Combobox(form, width=8, state="readonly", values=GENDER_CHOICES)
        self.gender_var.set(GENDER_CHOICES[0])
        self.phone_var = ttk.Entry(form, width=18)
        for column, (label, widget) in enumerate(
            (
                ("编号(建议手机号)", self.owner_var),
                ("姓名", self.name_var),
                ("性别", self.gender_var),
                ("电话", self.phone_var),
            )
        ):
            ttk.Label(form, text=label).grid(row=0, column=column * 2, padx=(0, 4), sticky="w")
            widget.grid(row=0, column=column * 2 + 1, padx=(0, 12), sticky="w")

        body = ttk.Frame(self)
        body.grid(row=1, column=0, sticky="nsew", pady=(10, 0))
        body.columnconfigure(0, weight=3)
        body.columnconfigure(1, weight=1)
        body.rowconfigure(0, weight=1)

        self.preview_box = tk.Frame(body, background="#101418")
        self.preview_box.grid(row=0, column=0, sticky="nsew", padx=(0, 10))
        self.preview = tk.Label(
            self.preview_box, text="无画面", anchor="center", background="#101418", foreground="#8ea0b5"
        )
        self.preview.place(relx=0.5, rely=0.5, anchor="center")
        self.preview_box.bind("<Configure>", self._on_preview_configure)
        self.badge = tk.Label(self.preview_box, text="", background="#7a1f1f", foreground="#ffffff", padx=6, pady=2)
        self.badge.place_forget()
        self.renderer = PreviewRenderer(self.preview, app.config.ui)

        side = ttk.Frame(body)
        side.grid(row=0, column=1, sticky="nsew")
        side.columnconfigure(0, weight=1)
        self.start_button = ttk.Button(side, text="开始采集并登记", command=self.start)
        self.start_button.grid(row=0, column=0, sticky="ew", pady=4)
        ttk.Button(side, text="打开摄像头", command=lambda: self.app.camera.start()).grid(row=1, column=0, sticky="ew", pady=4)
        toggles = ttk.Frame(side)
        toggles.grid(row=2, column=0, sticky="w", pady=(4, 0))
        self.preview_var = tk.BooleanVar(value=bool(app.config.ui.preview_enabled))
        self.box_var = tk.BooleanVar(value=bool(app.config.ui.show_boxes))
        # 注意：这里千万别再叫 name_var（会和上面的"姓名"输入框撞名，
        # 撞名后 self.name_var 变成 BooleanVar，点采集就报 'bool' object has no attribute 'strip'）
        self.show_name_var = tk.BooleanVar(value=bool(app.config.ui.show_names))
        ttk.Checkbutton(toggles, text="实时预览", variable=self.preview_var, command=self.on_preview_toggle).grid(row=0, column=0, padx=(0, 8))
        ttk.Checkbutton(toggles, text="显示人脸框", variable=self.box_var, command=self.on_box_toggle).grid(row=0, column=1, padx=(0, 8))
        ttk.Checkbutton(toggles, text="姓名", variable=self.show_name_var, command=self.on_name_toggle).grid(row=0, column=2)
        self.liveness_var = tk.BooleanVar(value=True)
        self.liveness_check = ttk.Checkbutton(side, text="采集前眨眼检查（轻量交互）", variable=self.liveness_var)
        self.liveness_check.grid(row=3, column=0, sticky="w", pady=(6, 0))
        self.progress = ttk.Progressbar(side, maximum=ENROLL_FRAMES)
        self.progress.grid(row=4, column=0, sticky="ew", pady=8)
        self.guide_label = ttk.Label(side, text="请保持单人入镜，轻微左右倾斜并自然眨眼", wraplength=240, justify="left")
        self.guide_label.grid(row=5, column=0, sticky="w")
        self.status_label = ttk.Label(side, text="", wraplength=240, justify="left", foreground="#555")
        self.status_label.grid(row=6, column=0, sticky="w", pady=(6, 0))
        ttk.Label(
            side,
            text="采集 %d 张清晰、独立的人脸照片，使用478点对齐与128维深度特征。眨眼检查用于近距离采集交互，不替代专业防照片/视频认证。" % ENROLL_FRAMES,
            wraplength=240,
            justify="left",
            foreground="#555",
        ).grid(row=7, column=0, sticky="w", pady=(10, 0))
        self.descriptor_label = ttk.Label(side, text="", wraplength=240, justify="left",
                                         foreground="#555")
        self.descriptor_label.grid(row=8, column=0, sticky="w")
        self.cancel_button = ttk.Button(side, text="取消本次采集", command=self._enroll_stop.set, state="disabled")
        self.cancel_button.grid(row=9, column=0, sticky="ew", pady=(8, 0))

    # ---------- 生命周期 ----------
    def on_show(self) -> None:
        self.start_tick(self.tick_interval(), self.tick)
        try:
            status = self.app.vision.status()
            self.descriptor_label.configure(
                text="当前特征：%s（%s）｜阈值 %.2f"
                % (
                    status.get("backend_text") or status.get("model_kind") or "-",
                    status.get("descriptor") or "-",
                    float(status.get("threshold", 0.0)),
                )
            )
        except Exception:
            pass

    def on_hide(self) -> None:
        self._enroll_stop.set()
        super().on_hide()
        self.renderer.release()

    def tick_interval(self) -> int:
        fps = max(1.0, float(self.app.config.ui.preview_fps))
        return max(33, int(1000.0 / fps))

    def _on_preview_configure(self, event) -> None:
        self.renderer.set_panel(event.width, event.height)

    def on_preview_toggle(self) -> None:
        self.app.config.ui.preview_enabled = bool(self.preview_var.get())
        if not self.app.config.ui.preview_enabled:
            self.renderer.clear()
            self.preview.configure(text="实时预览已关闭", image="")
            self.badge.place_forget()
            self._guidance = None
            self.guide_label.configure(text="实时预览已关闭，仍可采集")

    def on_box_toggle(self) -> None:
        self.app.config.ui.show_boxes = bool(self.box_var.get())

    def on_name_toggle(self) -> None:
        self.app.config.ui.show_names = bool(self.show_name_var.get())

    # ---------- 渲染 + 引导 ----------
    def tick(self) -> None:
        cfg = self.app.config.ui
        if not cfg.preview_enabled:
            return
        frame, age = self.app.camera.latest_with_age()
        if frame is None:
            self.preview.configure(text="无画面（%s）" % self.app.camera.state_text(), image="")
            self._set_guidance("没检测到人脸：摄像头没有画面")
            return
        reason = self.renderer.unavailable_reason()
        if reason:
            self.preview.configure(text=reason, image="")
            return
        preview_reader=getattr(self.app.vision,'latest_preview_sample',None)
        if preview_reader:
            detected_frame,entries,det_age,stale,_seq=preview_reader()
            if detected_frame is not None:frame=detected_frame
        else:entries,det_age,stale=self.app.vision.latest_detections()
        if self.renderer.render(frame, entries):
            note = self.renderer.fallback_note()
            if note and not self._fallback_notice:
                self._fallback_notice = True
                self.app.log(note)
        self._set_guidance_text(entries, stale, frame.shape)

    def _set_guidance_text(self, entries, stale, shape) -> None:
        """按检测状态给出引导语（只在文案变化时更新，避免 Tk 反复重排）。"""
        if self._busy:
            return
        if stale:
            text = "检测暂停：请保持画面稳定"
        elif not entries:
            text = "没检测到人脸：请正对镜头、靠近一些"
        elif len(entries) > 1:
            text = "检测到 %d 张脸：请只留一个人（最多同时识别 %d 张）" % (
                len(entries),
                int(self.app.config.vision.max_faces),
            )
        else:
            height, width = shape[:2]
            x, y, w, h = entries[0].box
            ratio = (w * h) / float(max(1, width * height))
            if ratio < 0.02:
                text = "距离太远：请靠近到 1 米以内（人脸占比 %.0f%%）" % (ratio * 100)
            elif ratio < 0.04:
                text = "稍远：请再靠近一点（人脸占比 %.0f%%）" % (ratio * 100)
            elif ratio > 0.6:
                text = "距离太近：请后退一点"
            else:
                text = "很好，保持不动…"
        self._set_guidance(text)
        self._set_badge("检测暂停" if stale else None)

    def _set_guidance(self, text: str) -> None:
        if text == self._guidance:
            return
        self._guidance = text
        self.guide_label.configure(text=text)

    def _set_badge(self, text) -> None:
        if text:
            self.badge.configure(text=text)
            self.badge.place(relx=0.02, rely=0.02, anchor="nw")
        else:
            self.badge.place_forget()

    # ---------- 采集 ----------
    def start(self) -> None:
        if self._busy:
            return
        owner_id = self.owner_var.get().strip()
        name = self.name_var.get().strip()
        if not owner_id or not name:
            messagebox.showwarning("住户采集", "编号和姓名必填")
            return
        if not self.app.vision.ready:
            messagebox.showinfo("住户采集", "识别模型仍在加载，请稍候")
            return
        if self.app.camera.latest() is None:
            messagebox.showinfo("住户采集", "没有画面，请先打开摄像头")
            return
        self._busy = True
        self._enroll_stop.clear()
        self.start_button.configure(state="disabled")
        self.liveness_check.configure(state="disabled")
        self.cancel_button.configure(state="normal")
        self.progress.configure(value=0)
        self.status_label.configure(text="采集中…")
        gender = normalize_gender(self.gender_var.get())
        phone = self.phone_var.get().strip()
        require_blink = bool(self.liveness_var.get())
        threading.Thread(
            target=self._work, args=(owner_id, name, gender, phone, require_blink), name="enroll", daemon=True
        ).start()

    def _work(self, owner_id: str, name: str, gender: str, phone: str, require_blink=True) -> None:
        try:
            cancelled = lambda: self._enroll_stop.is_set() or bool(getattr(self.app, '_closing', False))
            reference = None
            if require_blink:
                sample = check_blink(self.app.vision, self.app.camera, cancelled=cancelled,
                    on_status=lambda text: self.app.post(lambda text=text: self.status_label.configure(text=text)))
                # Bind subsequent clean photos to the person who completed the
                # interaction, using the existing SFace consistency threshold.
                reference = self.app.vision._dense.pipeline.encode(sample).copy()
            progress = lambda done, total: self.app.post(lambda: self._progress(done, total))
            prepared_samples = None
            if getattr(self.app.vision, '_dense', None) is not None:
                frames, prepared_samples = capture_dense_frames(self.app.vision,
                    ENROLL_FRAMES, .8, 15., progress=progress, cancelled=cancelled,
                    reference=reference)
            else:
                frames = capture_frames(self.app.camera, ENROLL_FRAMES, .2, 15.,
                    progress=progress, cancelled=cancelled)
            result = enroll_owner(self.app.data.store, self.app.vision, owner_id, name, frames, gender, phone,
                                  cancelled=cancelled, prepared_samples=prepared_samples)
            self.app.data.refresh()
            photo = result.get("photo_path") if isinstance(result, dict) else None
            self.app.post(lambda: self._done(None, owner_id, name, photo), critical=True)
        except EnrollmentCancelled as exc:
            self.app.post(lambda error=str(exc): self._done(error, owner_id, name, None), critical=True)
        except Exception as exc:
            self.app.post(lambda error=str(exc): self._done(error, owner_id, name, None), critical=True)

    def _progress(self, done: int, total: int) -> None:
        self.progress.configure(value=done, maximum=total)
        self.status_label.configure(text=("已采集 %d/%d 张，" % (done, total)) + ("缓慢向左转头", "缓慢向右转头", "稍微抬头或低头", "保持眼睛睁开", "完成")[min(4,max(0,done-1))])

    def _done(self, error, owner_id: str, name: str, photo=None) -> None:
        self._busy = False
        self.start_button.configure(state="normal")
        self.liveness_check.configure(state="normal")
        self.cancel_button.configure(state="disabled")
        if error:
            if error.startswith('采集已取消'):
                self.status_label.configure(text=error)
                return
            self.status_label.configure(text="登记失败：%s" % error)
            self.app.log("登记失败 %s：%s" % (owner_id, error))
            return
        detail = "登记成功：%s（%s）" % (name, owner_id)
        if photo:
            detail += "\n登记照已入库：%s" % photo
        self.status_label.configure(text=detail)
        self.app.log("住户登记成功：%s / %s（登记照 %s）" % (owner_id, name, photo or "未保存"))
        self.progress.configure(value=0)
