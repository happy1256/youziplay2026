"""设置页：单一 config.json 的编辑与热应用（改完立即重建摄像头与链路）。"""
from __future__ import annotations

import tkinter as tk
from tkinter import messagebox, ttk

from core.config import Config,ConfigError
from safety_yolov8.config import load_config,validate as validate_safety
from safety_yolov8.ipc import atomic_json
import json
from pathlib import Path

from .base import Page

FIELDS = [
    ("C30D UART3 云台与语音", [
        ("gimbal", "enabled", "启用云台", bool),
        ("serial", "gimbal_enabled", "启用 C30D 串口", bool),
        ("serial", "gimbal_port", "云台串口路径", str),
        ("serial", "gimbal_baud", "波特率(固件115200)", int),
        ("serial", "gimbal_auto_scan", "自动发现 USB 串口", bool),
        ("serial", "voice_port", "语音串口", str),
        ("serial", "voice_enabled", "启用语音模块", bool),
        ("serial", "mic_device", "麦克风设备", str),
        ("serial", "asr_model_dir", "ASR 模型目录", str),
    ]),
    ("预览", [
        ("ui", "preview_max_width", "预览最大宽", int),
        ("ui", "preview_max_height", "预览最大高", int),
        ("ui", "preview_fps", "预览帧率", float),
        ("ui", "preview_budget_pixels", "渲染像素预算", int),
        ("ui", "preview_fit", "缩放方式(fill/fit/stretch)", str),
        ("ui", "show_boxes", "显示人脸框", bool),
        ("ui", "show_names", "显示姓名与相似度", bool),
        ("ui", "only_largest_face", "只显示最大人脸", bool),
    ]),
    ("摄像头", [
        ("camera", "index", "设备号 /dev/videoN", int),
        ("camera", "device", "稳定设备路径(优先)", str),
        ("camera", "width", "宽度", int),
        ("camera", "height", "高度", int),
        ("camera", "fps", "帧率", int),
        ("camera", "backend", "后端(v4l2/any)", str),
        ("camera", "fourcc", "像素格式(MJPG/YUYV/空)", str),
        ("camera", "stale_after_ms", "掉线判定(ms)", int),
        ("camera", "read_timeout_ms", "读超时(ms)", int),
    ]),
    ("识别（阈值 / 相对间隔 / 陌生人归并）", [
        ("vision", "model_path", "模型路径(.onnx/.om)", str),
        ("vision", "embed_backend", "特征后端(onnx-cpu/onnx-ascend/om-acl/fallback)", str),
        ("vision", "match_threshold", "ONNX 比对阈值(0.45)", float),
        ("vision", "fallback_threshold", "降级(HOG)阈值(0.65)", float),
        ("vision", "match_margin", "相对间隔(0.06)", float),
        ("vision", "stranger_threshold", "陌生人同人阈值(0.60)", float),
        ("vision", "stranger_cluster_frames", "陌生人建档所需稳定帧数", int),
        ("vision", "face_margin", "人脸外扩倍数", float),
        ("vision", "dedupe_seconds", "同人事件去重(秒)", float),
        ("vision", "hog_reference_path", "HOG 平均脸参考向量", str),
    ]),
    ("检测（正脸 / 侧脸 / NMS）", [
        ("vision", "detection_width", "检测宽度(px)", int),
        ("vision", "detect_fps", "检测频率(Hz)", float),
        ("vision", "detect_max_age_ms", "检测结果有效期(ms)", int),
        ("vision", "recognition_period_ms", "识别周期(ms)", int),
        ("vision", "max_faces", "最多人脸数", int),
        ("vision", "min_face_size", "正脸最小尺寸", int),
        ("vision", "min_neighbors", "正脸 minNeighbors", int),
        ("vision", "scale_factor", "正脸 scaleFactor", float),
        ("vision", "profile_scan", "启用侧脸检测", bool),
        ("vision", "profile_min_neighbors", "侧脸 minNeighbors", int),
        ("vision", "profile_scale_factor", "侧脸 scaleFactor", float),
        ("vision", "profile_min_face_size", "侧脸最小尺寸", int),
        ("vision", "profile_clahe", "侧脸 CLAHE", bool),
        ("vision", "profile_tracker", "侧脸跟踪器", bool),
        ("vision", "profile_tracker_frames", "侧脸跟踪帧数", int),
        ("vision", "profile_width", "侧脸降采样宽度", int),
        ("vision", "profile_interval", "侧脸隔几帧跑", int),
        ("vision", "frontal_roi", "正脸 ROI 跟踪(提速)", bool),
        ("vision", "frontal_roi_pad", "ROI 外扩比例", float),
        ("vision", "frontal_full_interval", "每 N 帧全帧扫描", int),
        ("vision", "frontal_lost_frames", "连丢 N 帧强制全帧", int),
        ("vision", "nms_threshold", "NMS 阈值(0.3)", float),
        ("vision", "smooth_frames", "特征平滑帧数", int),
    ]),
    ("云台", [
        ("gimbal", "heartbeat_hz", "串口心跳频率(8~50Hz)", float),
        ("gimbal", "pan_sign", "水平误差方向(1/-1)", float),
        ("gimbal", "tilt_sign", "俯仰误差方向(1/-1)", float),
        ("gimbal", "jog_step_deg", "点动步进(度)", float),
        ("gimbal", "tracking_hz", "跟踪频率(Hz)", float),
        ("gimbal", "smoothing", "平滑系数", float),
        ("gimbal", "lost_timeout", "丢脸等待(秒)", float),
        ("gimbal", "target_x", "目标点 X(0~1)", float),
        ("gimbal", "target_y", "目标点 Y(0~1)", float),
        ("gimbal", "tolerance_x", "允许偏差 X(0~1)", float),
        ("gimbal", "tolerance_y", "允许偏差 Y(0~1)", float),
        ("gimbal", "micro_pan_pos_us", "水平正向微步PWM偏移(0~60us)", int),
        ("gimbal", "micro_pan_neg_us", "水平负向微步PWM偏移(0~60us)", int),
        ("gimbal", "micro_tilt_pos_us", "俯仰正向微步PWM偏移(0~60us)", int),
        ("gimbal", "micro_tilt_neg_us", "俯仰负向微步PWM偏移(0~60us)", int),
        ("gimbal", "microstep_deg", "微步估计角度(0.01~2.00度)", float),
    ]),
    ("语音对话 / DeepSeek / 播报", [
        ("llm", "asr_endpoint", "中英文识别服务地址", str),
        ("llm", "asr_backend", "识别后端(vosk/whisper)", str),
        ("llm", "asr_en_model_dir", "英文语音模型目录", str),
        ("llm", "asr_language", "识别语言(auto/zh/en)", str),
        ("llm", "stream_asr", "边收音边识别", bool),
        ("llm", "voice_enabled", "启动后开启语音对话", bool),
        ("llm", "require_wake_word", "需唤醒词才接受问题", bool),
        ("llm", "vad_threshold_dbfs", "语音触发阈值(dBFS)", float),
        ("llm", "wake_phrases", "唤醒词(逗号分隔)", str),
        ("llm", "wake_window_seconds", "唤醒后连续对话窗口(秒)", float),
        ("llm", "enabled", "启用对话服务", bool),
        ("llm", "endpoint", "本地模型地址", str),
        ("llm", "model", "本地模型名", str),
        ("llm", "api_enabled", "启用 DeepSeek API", bool),
        ("llm", "api_endpoint", "DeepSeek 接口地址", str),
        ("llm", "api_model", "DeepSeek 模型名", str),
        ("llm", "api_thinking", "启用API思考模式", bool),
        ("llm", "api_auto_thinking", "只在复杂问题时启用思考", bool),
        ("llm", "business_tools_enabled", "启用业务查询与DeepSeek工具", bool),
        ("llm", "qwen_preprocess_enabled", "千问后台意图辅助（不阻塞回答）", bool),
        ("llm", "api_reasoning_effort", "思考强度(low/high/max)", str),
        ("llm", "api_max_tokens", "API独立token预算", int),
        ("llm", "local_fallback_api", "本地故障时允许云端接替", bool),
        ("llm", "local_timeout_seconds", "本地模型超时(秒)", float),
        ("llm", "local_thinking", "启用本地思考模式", bool),
        ("llm", "local_thinking_budget", "本地思考token预算", int),
        ("llm", "local_max_tokens", "本地总生成token预算", int),
        ("llm", "local_history_turns", "本地携带最近对话轮数", int),
        ("llm", "local_history_max_chars", "本地历史字符预算", int),
        ("llm", "history_turns", "本次会话最多保留轮数", int),
        ("llm", "preset_file", "本地预设文案文件", str),
        ("llm", "api_key_env", "DeepSeek 密钥环境变量", str),
        ("llm", "api_key_file", "DeepSeek 密钥文件", str),
        ("llm", "api_timeout", "API超时(秒)", float),
        ("llm", "api_allow_images", "允许API接收画面", bool),
        ("llm", "api_fallback_local", "API故障改用本地", bool),
        ("llm", "regular_max_chars", "日常回复字数(≤50)", int),
        ("llm", "thinking_max_chars", "思考回复字数(≤80)", int),
        ("llm", "system_prompt", "系统提示词", str),
        ("llm", "timeout", "思考超时(秒)", float),
        ("llm", "max_tokens", "模型生成token上限", int),
        ("llm", "vad_silence_ms", "静音断句(ms)", int),
        ("llm", "auto_think", "识别后自动思考", bool),
        ("tts", "enabled", "语音播报", bool),
        ("tts", "engine", "引擎(piper/espeak-ng/espeak/空)", str),
        ("tts", "voice", "发音人(如 huayan)", str),
        ("tts", "speed", "语速(80~450)", int),
        ("tts", "volume", "音量(0~200)", int),
        ("tts", "alsa_device", "ALSA 设备(留空默认)", str),
        ("tts", "max_chars", "单句最大字数", int),
        ("tts", "interrupt", "新语音打断旧语音", bool),
        ("tts", "piper_endpoint", "Piper 本地服务地址", str),
        ("tts", "piper_length_scale", "Piper 语速倍率(越大越慢)", float),
        ("tts", "rvc_enabled", "启用 naxida RVC 音色转换", bool),
        ("tts", "rvc_endpoint", "RVC 本地服务地址", str),
        ("tts", "thinking_audio_path", "思考提示语缓存", str),
    ]),
    ("界面与存储", [
        ("ui", "font_size", "字号", int),
        ("ui", "preview_enabled", "启用实时预览", bool),
        ("storage", "output_dir", "数据目录", str),
        ("storage", "log_dir", "日志目录", str),
        ("storage", "retention_days", "识别/对话记录保留天数", int),
    ]),
]

SAFETY_FIELDS=[('enabled','启用安全检测',bool),('confidence','全局检测置信度',float),
               ('om_device_id','昇腾设备编号',int),('backend','后端(auto/om/onnx/pt)',str)]


def settings_fields(config):
    """Hide model controls which cannot apply under the API-only policy."""
    if not getattr(config.llm,'api_only',False):return FIELDS
    hidden={'endpoint','model','api_fallback_local','timeout','max_tokens'}
    return [(title,[item for item in items if not (
                item[0]=='llm' and (item[1].startswith('local_') or item[1] in hidden))])
            for title,items in FIELDS]


def save_safety_settings(root,values):
    cfg=load_config(root);cfg.update(values);validate_safety(cfg)
    path=Path(cfg['_config_path'])
    raw=json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
    raw.update(values);atomic_json(path,raw)


class SettingsPage(Page):
    title = "设置"

    def __init__(self, master, app) -> None:
        super().__init__(master, app)
        self.vars = {}
        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)

        canvas_frame = ttk.Frame(self)
        canvas_frame.grid(row=0, column=0, sticky="nsew")
        canvas_frame.rowconfigure(0, weight=1)
        canvas_frame.columnconfigure(0, weight=1)

        # 字段较多，窗口高度不够时需要滚动，否则下面的"保存"按钮会被裁掉
        canvas = tk.Canvas(canvas_frame, highlightthickness=0)
        canvas.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(canvas_frame, orient="vertical", command=canvas.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        canvas.configure(yscrollcommand=scroll.set)

        container = ttk.Frame(canvas)
        window_id = canvas.create_window((0, 0), window=container, anchor="nw")
        container.bind(
            "<Configure>", lambda _event: canvas.configure(scrollregion=canvas.bbox("all"))
        )
        canvas.bind(
            "<Configure>", lambda event: canvas.itemconfigure(window_id, width=event.width)
        )
        row = 0
        for group_title, items in settings_fields(app.config)+[('YOLO 安全检测（保存后重启 app 生效）',
                                          [('safety',key,label,kind) for key,label,kind in SAFETY_FIELDS])]:
            box = ttk.LabelFrame(container, text=group_title, padding=8)
            box.grid(row=row, column=0, sticky="ew", pady=(0, 8))
            box.columnconfigure(3, weight=1)
            for index, (section, field, label, kind) in enumerate(items):
                line, column = divmod(index, 2)
                cell = ttk.Frame(box)
                cell.grid(row=line, column=column * 2, sticky="w", padx=(0, 18), pady=3)
                ttk.Label(cell, text=label, width=18).grid(row=0, column=0, sticky="w")
                var = ttk.Entry(cell, width=22)
                var.grid(row=0, column=1, sticky="w")
                self.vars[(section, field)] = (var, kind)
            row += 1

        bar = ttk.Frame(self)
        bar.grid(row=1, column=0, sticky="ew", pady=(8, 0))
        ttk.Button(bar, text="保存并应用", command=self.save).grid(row=0, column=0, padx=4)
        ttk.Button(bar, text="重新加载", command=self.load_values).grid(row=0, column=1, padx=4)
        ttk.Button(bar, text="恢复默认", command=self.restore_defaults).grid(row=0, column=2, padx=4)

        self.status_label = ttk.Label(self, text="", wraplength=920, justify="left", foreground="#555")
        self.status_label.grid(row=2, column=0, sticky="w", pady=(8, 0))

    # ---------- 生命周期 ----------
    def on_show(self) -> None:
        self.load_values()

    def load_values(self) -> None:
        config = self.app.config
        safety=load_config(config.root_dir())
        for (section, field), (widget, kind) in self.vars.items():
            value = safety[field] if section=='safety' else getattr(getattr(config, section), field)
            widget.delete(0, "end")
            widget.insert(0, str(value))
        path = config.path if config.path else "(未保存)"
        warnings = config.warnings()
        vision=getattr(self.app,'vision',None)
        runtime=vision.status() if vision else {}
        if runtime.get('ready') and str(runtime.get('descriptor','')).startswith('mp478-sface128'):
            warnings=[warning for warning in warnings if not warning.startswith('未找到人脸模型')]
        text = "配置文件：%s" % path
        dialog=getattr(self.app,'dialog',None)
        if dialog is not None:
            text += "\n" + dialog.client.api_status()[1]
            text += "（密钥只放密钥文件，不要写进 config.json）"
        if warnings:
            text += "\n注意：" + "；".join(warnings)
        self.status_label.configure(text=text)

    # ---------- 操作 ----------
    def save(self) -> None:
        if getattr(self.app,'_attendance_mode_pending',False):
            self.status_label.configure(text='考勤模式正在切换，请在重启完成后再保存设置');return
        config = self.app.config
        candidate=Config.from_dict(config.to_dict());candidate.path=config.path;candidate.base_dir=config.base_dir
        safety_values={}
        try:
            for (section, field), (widget, kind) in self.vars.items():
                raw = widget.get().strip()
                if kind is bool:
                    value = raw.lower() in ("1", "true", "yes", "on", "是")
                elif kind is int:
                    value = int(raw)
                elif kind is float:
                    value = float(raw)
                else:
                    value = raw
                if section=='safety':safety_values[field]=value
                else:setattr(getattr(candidate, section), field, value)
            candidate.validate()
            check=load_config(config.root_dir());check.update(safety_values);validate_safety(check)
        except (ValueError, ConfigError) as exc:
            messagebox.showerror("设置未保存", "配置不合法：%s" % exc)
            self.load_values()
            return
        try:
            candidate.save()
            save_safety_settings(config.root_dir(),safety_values)
        except (OSError,ValueError) as exc:
            messagebox.showerror('设置未保存','写入配置失败：'+str(exc));return
        for section in ('serial','camera','vision','gimbal','llm','tts','ui','storage'):
            setattr(config,section,getattr(candidate,section))
        config.path=candidate.path
        self.app.log("配置已保存：%s" % config.path)
        self.app.apply_config()
        self.load_values()
        messagebox.showinfo("设置", "已保存。安全检测与字号等界面参数需重启 app 生效。其他配置已应用。")

    def restore_defaults(self) -> None:
        if getattr(self.app,'_attendance_mode_pending',False):
            self.status_label.configure(text='考勤模式正在切换，请在重启完成后再恢复默认');return
        if not messagebox.askyesno("恢复默认", "将用内置默认值覆盖当前配置（不删除数据），继续？"):
            return
        from core.config import Config

        config = self.app.config
        factory=config.root_dir()/'core/factory_config.json'
        try:defaults=Config.load(factory,base_dir=config.root_dir()) if factory.is_file() else Config()
        except (OSError,ValueError) as exc:
            messagebox.showerror('恢复默认','部署默认配置无法读取：'+str(exc));return
        defaults.path=config.path;defaults.base_dir=config.base_dir
        # Changing attendance databases requires the dedicated safe restart.
        defaults.storage.attendance_demo_mode=config.storage.attendance_demo_mode
        try:defaults.validate();defaults.save()
        except (OSError,ValueError,ConfigError) as exc:
            messagebox.showerror('恢复默认','默认配置未应用：'+str(exc));return
        for section in ("serial", "camera", "vision", "gimbal", "llm", "tts", "ui", "storage"):
            setattr(config, section, getattr(defaults, section))
        self.load_values()
        self.app.apply_config()
        self.app.log("配置已恢复默认值")
