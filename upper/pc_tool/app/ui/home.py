"""首页：实时画面（铺满 + 人脸框） + 关键状态 + 最近事件。"""
from __future__ import annotations

import time
import tkinter as tk
from tkinter import ttk,messagebox

from .base import Page, PreviewRenderer
from core.protocol import c30d


class HomePage(Page):
    title = "首页"

    def __init__(self, master, app) -> None:
        super().__init__(master, app)
        cfg = app.config
        self._last_events = 0.0
        self._label_cache = {}
        self._last_status = 0.0
        self._fallback_notice = False
        self._badge_state = None
        self._event_items = {}
        self._event_values = {}
        self._event_seq = 0
        self._event_records = {}

        body = ttk.Frame(self)
        body.grid(row=0, column=0, sticky="nsew")
        body.columnconfigure(0, weight=3)
        body.columnconfigure(1, weight=2)
        body.rowconfigure(0, weight=1)

        left = ttk.Frame(body)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 10))
        left.rowconfigure(0, weight=1)
        left.columnconfigure(0, weight=1)

        # 预览容器：尺寸由布局决定，画面按它渲染（不再"图小一圈黑边"）
        self.preview_box = tk.Frame(left, background="#101418")
        self.preview_box.grid(row=0, column=0, sticky="nsew")
        self.preview = tk.Label(
            self.preview_box, text="无画面", anchor="center", background="#101418", foreground="#8ea0b5"
        )
        self.preview.place(relx=0.5, rely=0.5, anchor="center")
        self.preview_box.bind("<Configure>", self._on_preview_configure)
        self.preview.bind('<Double-Button-1>',self.open_preview_detail)
        # 检测暂停角标（框过期时提示，避免框停在旧位置误导）
        self.badge = tk.Label(
            self.preview_box, text="", background="#7a1f1f", foreground="#ffffff", padx=6, pady=2
        )
        self.badge.place(relx=0.02, rely=0.02, anchor="nw")
        self.badge.place_forget()
        self.renderer = PreviewRenderer(self.preview, cfg.ui)

        actions = ttk.Frame(left)
        actions.grid(row=1, column=0, sticky="ew", pady=(8, 0))
        for index, (text, command) in enumerate(
            (
                ("打开摄像头", self.start_camera),
                ("关闭摄像头", self.stop_camera),
                ("重开摄像头", self.reopen_camera),
                ("开始跟踪", self.start_tracking),
                ("停止跟踪", self.stop_tracking),
            )
        ):
            ttk.Button(actions, text=text, command=command, width=12).grid(
                row=0, column=index, padx=3, pady=3, sticky="ew"
            )
            actions.columnconfigure(index, weight=1)
        toggles = ttk.Frame(actions)
        toggles.grid(row=1, column=0, columnspan=5, sticky="w", pady=(2, 0))
        self.preview_var = tk.BooleanVar(value=bool(cfg.ui.preview_enabled))
        self.box_var = tk.BooleanVar(value=bool(cfg.ui.show_boxes))
        self.name_var = tk.BooleanVar(value=bool(cfg.ui.show_names))
        self.largest_var = tk.BooleanVar(value=bool(cfg.ui.only_largest_face))
        ttk.Checkbutton(toggles, text="实时预览", variable=self.preview_var, command=self.on_preview_toggle).grid(row=0, column=0, padx=(0, 10))
        ttk.Checkbutton(toggles, text="显示人脸框", variable=self.box_var, command=self.on_box_toggle).grid(row=0, column=1, padx=(0, 10))
        ttk.Checkbutton(toggles, text="显示姓名与相似度", variable=self.name_var, command=self.on_name_toggle).grid(row=0, column=2, padx=(0, 10))
        ttk.Checkbutton(toggles, text="只显示最大人脸", variable=self.largest_var, command=self.on_largest_toggle).grid(row=0, column=3)
        ttk.Label(toggles,text='双击人脸框或识别记录可查看资料和照片',foreground='#555').grid(row=1,column=0,columnspan=4,sticky='w')

        right = ttk.Frame(body)
        right.grid(row=0, column=1, sticky="nsew")
        right.columnconfigure(0, weight=1)

        status = ttk.LabelFrame(right, text="运行状态", padding=8)
        status.grid(row=0, column=0, sticky="ew")
        status.columnconfigure(1, weight=1)
        self.labels = {}
        for index, (key, text) in enumerate(
            (
                ("camera", "摄像头"),
                ("detect", "人脸检测"),
                ("gimbal", "云台链路"),
                ("tracking", "跟踪"),
                ("vision", "识别模型"),
                ("safety", "安全检测"),
                ("voice", "外接语音串口"),
                ("dialog", "本地语音对话"),
            )
        ):
            ttk.Label(status, text=text, width=10).grid(row=index, column=0, sticky="w", pady=2)
            value = ttk.Label(status, text="-", foreground="#444")
            value.grid(row=index, column=1, sticky="w", pady=2)
            self.labels[key] = value

        quick = ttk.LabelFrame(right, text="快捷操作", padding=8)
        quick.grid(row=1, column=0, sticky="ew", pady=(10, 0))
        self.center_button=ttk.Button(quick,text='云台回中',command=self.center_gimbal)
        self.center_button.grid(row=0,column=0,padx=4,pady=4,sticky='ew')
        ttk.Button(quick, text="住户采集", command=lambda: self.app.show_page("enroll")).grid(row=0, column=1, padx=4, pady=4, sticky="ew")
        ttk.Button(quick, text="打开设置", command=lambda: self.app.show_page("settings")).grid(row=0, column=2, padx=4, pady=4, sticky="ew")

        events = ttk.LabelFrame(right, text="最近事件", padding=8)
        events.grid(row=2, column=0, sticky="nsew", pady=(10, 0))
        events.rowconfigure(0, weight=1)
        events.columnconfigure(0, weight=1)
        right.rowconfigure(2, weight=1)
        self.events_tree = ttk.Treeview(events, columns=("time", "kind", "name", "score"), show="headings", height=8)
        for column, text, width in (
            ("time", "时间", 150),
            ("kind", "类型", 80),
            ("name", "对象", 120),
            ("score", "相似度", 70),
        ):
            self.events_tree.heading(column, text=text)
            self.events_tree.column(column, width=width, anchor="w")
        self.events_tree.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(events, orient="vertical", command=self.events_tree.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.events_tree.configure(yscrollcommand=scroll.set)
        self.events_tree.bind('<Double-Button-1>',self.open_event_detail)
        self.events_tree.bind('<Return>',lambda event:self.open_event_detail())
        ttk.Button(events,text='查看所选记录详情',command=self.open_event_detail).grid(row=1,column=0,columnspan=2,sticky='ew',pady=(5,0))

    # ---------- 生命周期 ----------
    def on_show(self) -> None:
        self.refresh_status()
        self.refresh_events()
        self.start_tick(self.tick_interval(), self.tick)

    def on_hide(self) -> None:
        super().on_hide()
        self.renderer.release()  # 切页后不再渲染，也不再持有 Tk 图像

    def tick_interval(self) -> int:
        fps = max(1.0, float(self.app.config.ui.preview_fps))
        lag = float(getattr(self.app, "_lag_ms", 0.0))
        cost = float(getattr(getattr(self, "renderer", None), "last_cost_ms", 0.0))
        if lag >= 80.0 or cost >= 50.0:
            fps = min(fps, 12.0)
        elif lag >= 40.0 or cost >= 35.0:
            fps = min(fps, 15.0)
        return max(33, int(1000.0 / fps))

    def _on_preview_configure(self, event) -> None:
        self.renderer.set_panel(event.width, event.height)

    def open_event_detail(self,event=None):
        if event is not None and hasattr(event,'y'):
            item=self.events_tree.identify_row(event.y)
            if not item:return
            self.events_tree.selection_set(item);self.events_tree.focus(item)
        selection=self.events_tree.selection()
        if not selection:messagebox.showinfo('识别记录','请先选中一条记录');return
        record=self._event_records.get(selection[0])
        if not record or record.get('id') is None:
            messagebox.showinfo('识别记录','记录尚未写入数据库，请稍后刷新');return
        from .details import show_face_details
        show_face_details(self.app,'event',record['id'])

    def open_preview_detail(self,event):
        renderer=self.renderer;plan=renderer.last_plan
        if plan is None:return
        entries=list(getattr(renderer,'_last_entries',[]))
        if self.app.config.ui.only_largest_face and entries:
            entries=[max(entries,key=lambda entry:entry.box[2]*entry.box[3])]
        hits=[]
        for entry in entries:
            x,y,w,h=plan.map_box(entry.box)
            if x<=event.x<=x+w and y<=event.y<=y+h:hits.append(entry)
        if not hits:return
        entry=min(hits,key=lambda face:face.box[2]*face.box[3])
        from .details import show_face_details
        if entry.is_owner and entry.owner_id:show_face_details(self.app,'owner',entry.owner_id)
        elif getattr(entry,'stranger_id',''):show_face_details(self.app,'stranger',entry.stranger_id)
        else:show_face_details(self.app,'live',dict(name=entry.name,score=entry.score,
            status=getattr(entry,'status_text','身份尚未确认'),frame=renderer._last_frame,box=entry.box))

    # ---------- 操作 ----------
    def start_camera(self) -> None:
        self.app.camera.start()

    def center_gimbal(self):
        link=self.app.control.gimbal
        if link is None or not link.ready():messagebox.showinfo('云台','请先连接云台');return
        version=getattr(link,'firmware_version','')
        if not c30d.supports_position_firmware(version):
            messagebox.showinfo('云台','当前微步固件不支持位置回中' if c30d.is_microstep_firmware(version) else
                '固件版本尚未确认，暂不发送位置回中指令');return
        self.app.control.stop_tracking();self.app.control.center()

    def stop_camera(self) -> None:
        self.app.run_background("camera-stop", self.app.camera.stop, "关闭摄像头失败")

    def reopen_camera(self) -> None:
        """摄像头掉线后手动硬复位（release + 重新打开）。"""
        def reopen():
            self.app.camera.reopen()
            self.app.log("已触发摄像头重开")
        self.app.run_background("camera-reopen", reopen, "重开摄像头失败")

    def start_tracking(self) -> None:
        self.app.control.start_tracking(self.app.camera, self.app.vision)

    def stop_tracking(self) -> None:
        self.app.control.stop_tracking()

    def on_preview_toggle(self) -> None:
        self.app.config.ui.preview_enabled = bool(self.preview_var.get())
        if not self.app.config.ui.preview_enabled:
            self.renderer.clear()
            self.preview.configure(text="实时预览已关闭（勾选恢复）", image="")
            self._set_badge(None)
        else:
            self.preview.configure(text="")
        self.start_tick(self.tick_interval(), self.tick)

    def on_box_toggle(self) -> None:
        self.app.config.ui.show_boxes = bool(self.box_var.get())

    def on_name_toggle(self) -> None:
        self.app.config.ui.show_names = bool(self.name_var.get())

    def on_largest_toggle(self) -> None:
        self.app.config.ui.only_largest_face = bool(self.largest_var.get())

    # ---------- 渲染 ----------
    def tick(self) -> None:
        cfg = self.app.config.ui
        if cfg.preview_enabled:
            frame, age = self.app.camera.latest_with_age()
            if frame is None:
                self.preview.configure(text="无画面（%s）" % self.app.camera.state_text(), image="")
            else:
                reason = self.renderer.unavailable_reason()
                if reason:
                    self.preview.configure(text=reason, image="")
                else:
                    preview_reader=getattr(self.app.vision,'latest_preview_sample',None)
                    if preview_reader:
                        detected_frame,entries,det_age,stale,_seq=preview_reader()
                        if detected_frame is not None:frame=detected_frame
                    else:entries,det_age,stale=self.app.vision.latest_detections()
                    tracking_info = self.app.control.snapshot().get("tracking_info") or {}
                    if self.renderer.render(frame, entries, tracking_info=tracking_info if tracking_info.get("target_point") else None):
                        note = self.renderer.fallback_note()
                        if note and not self._fallback_notice:
                            self._fallback_notice = True
                            self.app.log(note)
                    self._set_badge("检测暂停" if stale else None)
        now = time.monotonic()
        if not cfg.preview_enabled or now - self._last_status > 0.5:
            self._last_status = now
            self.refresh_status()
        if now - self._last_events > 2.0:
            self.refresh_events()
        self.set_tick_interval(self.tick_interval())

    def _set_badge(self, text) -> None:
        if text == self._badge_state:
            return
        self._badge_state = text
        if text:
            self.badge.configure(text=text)
            self.badge.place(relx=0.02, rely=0.02, anchor="nw")
        else:
            self.badge.place_forget()

    # ---------- 状态 ----------
    def refresh_status(self) -> None:
        from safety_yolov8.ui_status import safety_badge
        safety=getattr(self.app,'safety',None)
        text,ok=safety_badge(safety.status() if safety else {'stage':'disabled'})
        self._set('safety',text,ok)
        app = self.app
        camera = app.camera.stats()
        self._set("camera", "%s｜%d 帧｜%.1f fps" % (camera["state_text"], camera["frames"], camera["fps"]), camera["state"] == "online")

        vision = app.vision.status()
        if vision["analyzer"]:
            self._set("detect", "%.1f Hz｜%.0f ms/帧｜%d 帧" % (vision["detect_fps"], vision["detect_ms"], vision["analyzed_frames"]), True)
        elif not vision["ready"]:
            self._set("detect", "等待模型加载", False)
        else:
            self._set("detect", "未运行", False)

        snapshot = app.control.snapshot()
        gimbal = snapshot["gimbal"]
        version=gimbal.get('firmware_version') if gimbal else None
        self.center_button.configure(state='normal' if gimbal and gimbal.get('healthy') and
            c30d.supports_position_firmware(version) else 'disabled',
            text='回中（固件不支持）' if c30d.is_microstep_firmware(version) else
                 '回中（待确认固件）' if gimbal and not c30d.supports_position_firmware(version) else '云台回中')
        if gimbal is None:
            self._set("gimbal", "未启动", False)
        else:
            healthy = gimbal["healthy"] and gimbal["state"] == "online"
            # tx_age >= 999 表示"从没发过"，别再显示 999000ms
            age_text = "未连接" if gimbal["tx_age"] >= 999 else "%.0fms 前发送" % (gimbal["tx_age"] * 1000)
            micro = ("｜微步已配置" if gimbal.get("microstep_configured") else
                     "｜微步待配置")
            self._set(
                "gimbal",
                "%s｜pan %.1f° tilt %.1f°｜%s%s" %
                (gimbal["state"], gimbal["pan"], gimbal["tilt"], age_text, micro),
                healthy,
            )
        tracking_info = snapshot.get("tracking_info") or {}
        tx, ty = tracking_info.get("target_point", (app.config.gimbal.target_x, app.config.gimbal.target_y))
        if tracking_info.get("valid"):
            fx, fy = tracking_info.get("face_center", (0.0, 0.0))
            track_text = "运行中｜目标 %.2f,%.2f｜人脸 %.2f,%.2f" % (tx, ty, fx, fy)
        else:
            track_text = ("运行中｜目标 %.2f,%.2f｜等待人脸" % (tx, ty)
                          if snapshot["tracking"] else "已停止｜目标 %.2f,%.2f" % (tx, ty))
        if tracking_info.get('warning'):track_text=tracking_info['warning']
        if tracking_info.get('recovery_note') and not tracking_info.get('valid'):
            track_text+='｜'+tracking_info['recovery_note']
        if tracking_info.get('status_reason'):track_text+='｜'+tracking_info['status_reason']
        self._set("tracking", track_text, snapshot["tracking"])
        if not vision["ready"]:
            text = "加载中…"
        else:
            width = int(vision.get("detection_width") or 0)
            range_text = ("｜检测%d%s" %
                          (width, "远距" if vision.get("long_range") else "")) if width else ""
            text = "%s%s｜阈值 %.2f｜间隔 %.2f" % (
                vision.get("backend_text") or vision["model_kind"],
                range_text,
                vision["threshold"],
                app.config.vision.match_margin,
            )
        self._set("vision", text, bool(vision["ready"]))
        voice_text=snapshot["voice"]
        if not app.config.serial.voice_enabled:
            voice_text="未启用（不影响麦克风对话）"
        self._set("voice", voice_text, snapshot["voice"] == "online")
        dialog_service=getattr(app,"dialog",None)
        dialog=dialog_service.snapshot() if dialog_service is not None else {"stage":"未启动","listening":False}
        audio_running=bool(getattr(getattr(app,"audio",None),"running",False))
        if not app.config.llm.enabled:
            dialog_text="已关闭"
            dialog_ok=False
        elif dialog.get("listening") and audio_running:
            dialog_text="监听中｜%s" % dialog.get("stage","待命")
            dialog_ok=dialog.get("stage") != "错误"
        else:
            dialog_text="监听暂停｜%s" % dialog.get("stage","待命")
            dialog_ok=False
        self._set("dialog",dialog_text,dialog_ok)

    def _set(self, key: str, text: str, ok=None) -> None:
        """只在内容变化时 configure（VNC 上每次 configure 都是一次 X 往返）。"""
        label = self.labels[key]
        color = "#333" if ok is None else ("#1a7f37" if ok else "#b42318")
        signature = (text, color)
        if self._label_cache.get(key) == signature:
            return
        self._label_cache[key] = signature
        label.configure(text=text, foreground=color)

    def refresh_events(self) -> None:
        self._last_events = time.monotonic()
        rows = self.app.data.events(60)
        if not hasattr(self,'_event_records'):self._event_records={}
        wanted = []
        for row in rows:
            def value(name, default=None):
                try:
                    item = row[name]
                except (KeyError, IndexError, TypeError):
                    item = getattr(row, name, default)
                return default if item is None else item

            event_id = value("id", None)
            key = (("id", int(event_id)) if event_id is not None else
                   ("event", value("event_time", ""), value("kind", ""),
                    value("name", ""), value("stranger_id", "")))
            values = (value("event_time", ""), value("kind", ""),
                      value("name", "") or value("stranger_id", ""),
                      "%.2f" % float(value("score", 0.0)))
            iid = self._event_items.get(key)
            if iid is None:
                self._event_seq += 1
                iid = "event-%d" % self._event_seq
                self.events_tree.insert("", "end", iid=iid, values=values)
                self._event_items[key] = iid
            elif self._event_values.get(key) != values:
                self.events_tree.item(iid, values=values)
            self._event_values[key] = values
            self._event_records[iid]={name:value(name) for name in ('id','owner_id','stranger_id','name','kind','snap_path')}
            wanted.append(key)

        keep = set(wanted)
        for key in list(self._event_items):
            if key in keep:
                continue
            removed=self._event_items.pop(key);self.events_tree.delete(removed)
            self._event_records.pop(removed,None)
            self._event_values.pop(key, None)
        for index, key in enumerate(wanted):
            self.events_tree.move(self._event_items[key], "", index)
