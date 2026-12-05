"""香橙派上位机入口：一套 Tk 界面 + 后台服务，替代 guard_app.py / opi_host/main.py 两套旧界面。

    python3 app/main.py                     # 有桌面/VNC 时正常开窗
    python3 app/main.py --headless          # 无桌面：只跑服务，Ctrl-C 退出
    python3 app/main.py --web 8000          # 额外提供浏览器界面（MJPEG）
    python3 app/main.py --config ../core/config.json
"""
from __future__ import annotations

import argparse
import math
import os
import queue
import signal
import sys
import threading
import time
import tkinter as tk
from collections import deque
from pathlib import Path
from tkinter import font as tkfont
from tkinter import messagebox, ttk
from typing import Callable, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.services.audio import AudioMonitor  # noqa: E402
from app.services.camera import CameraService  # noqa: E402
from app.services.control import ControlService  # noqa: E402
from app.services.data import DataFacade  # noqa: E402
from app.services.vision import VisionService  # noqa: E402
from safety_yolov8 import attach_safety  # optional, standard-library-only entry
from safety_yolov8.bridge import DisabledSafety  # noqa: E402
from app.ui import PAGE_CLASSES  # noqa: E402
from core import log as applog  # noqa: E402
from core.config import Config, ConfigError  # noqa: E402
from core.scheduling import LatestJsonMirror, set_current_thread_nice  # noqa: E402

APP_TITLE = "安保巡查上位机 · C30D UART3 云台"


def resolve_default_config() -> Path:
    here = Path(__file__).resolve().parent
    root = here.parent
    candidates = [
        root / "core" / "config.json",
        root / "opi_host" / "config.json",
        Path.cwd() / "core" / "config.json",
        Path.cwd() / "opi_host" / "config.json",
    ]
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return candidates[0]


def ensure_display() -> Optional[str]:
    """没有 DISPLAY 时，尝试从 /tmp/.X11-unix 里挑一个能连上的（VNC 常见 :0/:1）。"""
    current = os.environ.get("DISPLAY", "")
    if current and _display_alive(current):
        return current
    socket_dir = Path("/tmp/.X11-unix")
    if socket_dir.is_dir():
        for socket in sorted(socket_dir.glob("X*")):
            candidate = ":" + socket.name[1:]
            if _display_alive(candidate):
                os.environ["DISPLAY"] = candidate
                return candidate
    return None


def _display_alive(display: str) -> bool:
    import subprocess

    try:
        result = subprocess.run(
            ["xdpyinfo", "-display", display],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=3,
        )
        return result.returncode == 0
    except Exception:
        # 没有 xdpyinfo 时退化为"套接字存在即认为可用"
        if display.startswith(":"):
            return (Path("/tmp/.X11-unix") / ("X" + display[1:])).exists()
        return False


_instance_lock = None


def acquire_single_instance(lock_path: Path):
    """同一台机器只允许一个界面实例：避免两个进程抢同一个串口/摄像头。

    返回持有的文件句柄（必须保持引用），拿不到锁时返回 None。
    """
    global _instance_lock
    try:
        import fcntl
    except ImportError:  # Windows 开发机上不加锁
        return True
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(lock_path, "w")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    handle.write(str(os.getpid()))
    handle.flush()
    _instance_lock = handle
    return handle


class GuardApp:
    def __init__(self, config: Config, args: argparse.Namespace) -> None:
        self.config = config
        self.args = args
        applog.setup(config.log_dir())  # 幂等：直接构造 GuardApp（测试/嵌入式启动）时也能拿到文件日志
        self.logger = applog.get_logger("guard.app")
        self.root = tk.Tk()
        self.root.title(APP_TITLE + (' · 演示模式' if getattr(config.storage,'attendance_demo_mode',False) else ' · 正式模式'))
        self.root.geometry("%dx%d" % (config.ui.window_width, config.ui.window_height))
        self.root.minsize(960, 640)
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.root.report_callback_exception = self._tk_exception
        self._setup_style()

        self._queue: "queue.Queue[Callable[[], None]]" = queue.Queue(maxsize=512)
        self._queue_tick_id = None
        self._ui_callbacks_dropped = 0
        self._pages = {}
        self._current = None
        self._errors = 0
        self._closing = False
        self._restart_requested = False
        self._attendance_mode_pending = False
        self._api_configured = None
        self._lag_ms = 0.0
        self._lag_samples = deque(maxlen=600)
        self._face_age_samples = deque(maxlen=600)
        self._last_tick = time.monotonic()
        self._last_log = None
        self._last_log_index = "1.0"
        self._repeat = 1
        self._status_cache = {}
        self._last_perf = 0.0
        self._background_lock = threading.Lock()
        self._background = {}
        self._startup_phase = "created"
        self._startup_stage_at = time.monotonic()
        self._vision_load_started = False
        self._prewarm_started = False
        self._recognition_queue = queue.Queue(maxsize=8)
        self._recognition_stop = threading.Event()
        self._recognition_thread = None
        self._recognition_dropped = 0
        perf_dir = Path("/dev/shm") if Path("/dev/shm").is_dir() else config.log_dir()
        perf_uid = getattr(os, "getuid", lambda: 0)()
        self._perf_mirror = LatestJsonMirror(perf_dir / ("guard-performance-%d.json" % perf_uid))

        self.data = DataFacade(config, on_error=self._on_error)
        self.camera = CameraService(config.camera, on_state=self._on_camera_state, on_error=self._on_error)
        self.vision = VisionService(config.vision, config.root_dir(), on_state=self.log)
        self.control = ControlService(config, on_log=self.log, on_error=self._on_error)
        # USB 麦克风：插上就能收音，页面上有电平条；本地 ASR 装了才有文字
        self.audio = AudioMonitor(
            config.serial.mic_device,
            on_level=self._on_audio_level,
            on_error=self._on_error,
        )
        self._audio_level = {"rms": 0.0, "dbfs": -90.0, "peak": 0.0, "speaking": False, "device": ""}
        from app.services.llm import LlmClient
        from app.services.tts_local import QueuedSpeaker as Speaker
        self.llm = LlmClient(
            system_prompt=config.llm.system_prompt,
            timeout=config.llm.timeout,
            max_tokens=config.llm.max_tokens,
            on_log=self.log,
            enabled=config.llm.enabled and not getattr(config.llm,'api_only',False),
            endpoint=config.llm.endpoint,
            model=config.llm.model,
        )
        self.tts = Speaker(
            voice=config.tts.voice,
            speed=config.tts.speed,
            volume=config.tts.volume,
            on_log=self.log,
            enabled=config.tts.enabled,
            engine=config.tts.engine,
            alsa_device=config.tts.alsa_device,
            max_chars=config.tts.max_chars,
            interrupt=config.tts.interrupt,
            piper_endpoint=config.tts.piper_endpoint,
            piper_length_scale=config.tts.piper_length_scale,
            piper_voice=config.tts.piper_voice,
            piper_speaker_id=config.tts.piper_speaker_id,
            rvc_enabled=config.tts.rvc_enabled,
            rvc_endpoint=config.tts.rvc_endpoint,
        )
        from app.services.alert_audio import AlertAudioCache
        self.alerts = AlertAudioCache(
            root=Path(config.root_dir()) / "data" / "voice",
            endpoint=config.tts.piper_endpoint,
            length_scale=config.tts.piper_length_scale,
            volume=config.tts.volume / 100.0,
            engine=config.tts.engine,
            espeak_voice=config.tts.voice,
            espeak_speed=config.tts.speed,
            piper_voice=config.tts.piper_voice,
            piper_speaker_id=config.tts.piper_speaker_id,
        )
        try:
            import json as _json
            _classes = _json.loads((Path(config.root_dir()) / "safety_classes.json").read_text("utf-8"))
            self.alerts.set_phrases({int(c["id"]): c.get("phrase", "") for c in _classes.get("classes", [])})
            # 启动即后台预生成告警语音, 消除首次播报的合成延迟(改文案/语速后也会重建)
            _pairs = [(int(c["id"]), c.get("phrase", "")) for c in _classes.get("classes", [])
                      if c.get("enabled", True) and c.get("phrase")]
            _pairs.append((-1,'收到，我想一下。'))
            self._alert_pairs = _pairs
        except Exception:
            self._alert_pairs = []

        from app.services.local_dialog import ConversationService
        from app.services.attendance import AttendanceRepository,AttendanceService
        if getattr(config.storage,'attendance_demo_mode',False):
            from app.services.demo_attendance import prepare_demo_repository
            attendance_repo=prepare_demo_repository(self.data.store.path,
                config.output_dir()/'demo/attendance_demo.db',config.output_dir()/'exports/attendance-demo')
        else:
            attendance_repo=AttendanceRepository(self.data.store.path,config.output_dir()/'exports/attendance')
            attendance_repo.mode='formal'
        self.attendance=AttendanceService(attendance_repo,self.vision,self._on_error)
        self.dialog = ConversationService(self)
        self.run_background('competition-api-status',self._refresh_api_status)
        from app.services.recognition_hints import RecognitionHints
        self.recognition_hints=RecognitionHints(self)
        self.safety = DisabledSafety("等待基础服务就绪")
        self._build_layout()
        # A small permanent pump keeps cross-thread UI callbacks below one
        # status interval (200 ms) while still yielding to normal Tk events.
        self._queue_tick_id = self.root.after(8, lambda: self._drain_ui_queue(schedule=True))
        self.root.after(int(config.ui.status_interval_ms), self._status_tick)
        # Let Tk paint a responsive first window before any model is loaded.
        self.root.after_idle(self._start_services)

    # ---------- 界面 ----------
    def _setup_style(self) -> None:
        family = ("WenQuanYi Micro Hei" if Path("/usr/share/fonts/truetype/wqy/wqy-microhei.ttc").exists()
                  else "WenQuanYi Zen Hei" if Path("/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc").exists()
                  else "TkDefaultFont")
        base = tkfont.nametofont("TkDefaultFont")
        size = self.config.ui.font_size
        for name in ("TkDefaultFont", "TkTextFont", "TkMenuFont", "TkHeadingFont"):
            try:
                tkfont.nametofont(name).configure(family=family, size=size)
            except Exception:
                pass
        _ = base
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure("Treeview", rowheight=int(size * 1.9))

    def _build_layout(self) -> None:
        nav = ttk.Frame(self.root, padding=(10, 8))
        nav.pack(side="top", fill="x")
        self.nav_buttons = {}
        for cls in PAGE_CLASSES:
            button = ttk.Button(nav, text=cls.title, width=10, command=lambda key=cls.__name__: self.show_page(key))
            button.pack(side="left", padx=3)
            self.nav_buttons[cls.__name__] = button
        ttk.Button(nav,text='开机检查',command=self.open_competition_health).pack(side='right',padx=4)

        self.container = ttk.Frame(self.root)
        self.container.pack(side="top", fill="both", expand=True)
        self.container.rowconfigure(0, weight=1)
        self.container.columnconfigure(0, weight=1)

        status = ttk.Frame(self.root, padding=(10, 4))
        status.pack(side="top", fill="x")
        self.status_labels = {}
        for key in ("gimbal", "camera", "vision", "perf", "errors"):
            label = ttk.Label(status, text="-", padding=(0, 0, 16, 0))
            label.pack(side="left")
            self.status_labels[key] = label

        log_frame = ttk.Frame(self.root, padding=(10, 0, 10, 8))
        log_frame.pack(side="bottom", fill="both")
        self.log_text = tk.Text(log_frame, height=7, wrap="none", state="disabled", background="#f7f8fa")
        self.log_text.pack(side="left", fill="both", expand=True)
        scroll = ttk.Scrollbar(log_frame, orient="vertical", command=self.log_text.yview)
        scroll.pack(side="right", fill="y")
        self.log_text.configure(yscrollcommand=scroll.set)
        for index, line in enumerate(applog.recent(40)):
            self._append_log(line)
            _ = index
        applog.subscribe(self._from_thread(self._append_log))

        self.show_page(PAGE_CLASSES[0].__name__)

    def show_page(self, key: str) -> None:
        aliases={cls.__name__.replace('Page','').lower():cls.__name__ for cls in PAGE_CLASSES}
        aliases.update({cls.title:cls.__name__ for cls in PAGE_CLASSES})
        key=aliases.get(key,key)
        page_cls = next((cls for cls in PAGE_CLASSES if cls.__name__ == key), None)
        if page_cls is None:
            self.log('未找到页面：'+str(key));return False
        if self._current is not None:
            try:
                self._current.on_hide()
                self._current.pack_forget()
            except Exception:
                pass
        page = self._pages.get(key)
        if page is None:
            page = page_cls(self.container, self)
            self._pages[key] = page
        page.pack(fill="both", expand=True)
        page.on_show()
        self._current = page
        return True

    # ---------- 服务 ----------
    def _start_services(self) -> None:
        if self._closing or self._startup_phase != "created":
            return
        # Safety-critical/lightweight services first. Model loading is staged by
        # _startup_tick and never races the first Tk paint.
        self.control.start()
        self.camera.start()
        self.data.start()   # 数据库读放到后台线程，UI 线程不碰 SQLite
        if hasattr(self,'attendance'):self.attendance.start()
        if hasattr(self,'recognition_hints'):self.recognition_hints.start()
        self._start_recognition_writer()
        # Detection events are persisted by a bounded writer, never by the
        # geometry/identity worker itself.
        self.vision.set_event_sink(self._queue_recognition)
        # 识别线程要读到已建档陌生人特征，才能把"同一个人"的多次抓拍并成一条
        self.vision.set_stranger_source(self.data.stranger_records)
        self._advance_startup("wait-camera", "基础链路已启动，等待摄像头首帧")
        self.root.after(50, self._startup_tick)

    def _advance_startup(self, phase: str, message: str = "") -> None:
        self._startup_phase = phase
        self._startup_stage_at = time.monotonic()
        if message:
            self.log(message)

    def _startup_tick(self) -> None:
        """State-driven startup: only one heavy stage is admitted at a time."""
        if self._closing or self._startup_phase == "complete":
            return
        now = time.monotonic()
        elapsed = now - self._startup_stage_at

        # A timed-out model load may still finish later; start its analyzer as
        # soon as it becomes ready without restarting any other service.
        if self._vision_load_started and self.vision.ready and not self.vision.analyzer_running:
            self.vision.start_analyzer(self.camera, self.data.owner_vectors)

        if self._startup_phase == "wait-camera":
            frame, _age = self.camera.latest_with_age()
            if frame is not None or elapsed >= 2.0:
                self.vision.start()
                self._vision_load_started = True
                self._advance_startup("wait-vision", "摄像头链路已就绪，开始加载人脸模型")
        elif self._startup_phase == "wait-vision":
            if self.vision.ready or elapsed >= 20.0:
                if self.vision.ready:
                    self.vision.start_analyzer(self.camera, self.data.owner_vectors)
                self._advance_startup("wait-face", "人脸阶段已接入，等待首轮分析")
        elif self._startup_phase == "wait-face":
            if self.vision.analyzed_frames > 0 or elapsed >= 2.0:
                self.run_background("audio-start", self.start_audio, "启动麦克风失败")
                self._advance_startup("wait-audio", "人脸链路稳定，启动麦克风前端")
        elif self._startup_phase == "wait-audio":
            if self.audio.running or elapsed >= 2.0:
                self.safety = attach_safety(self)
                self._advance_startup("wait-safety", "音频前端已启动，加载隔离安全检测进程")
        elif self._startup_phase == "wait-safety":
            stage = self.safety.status().get("stage", "disabled")
            if stage in ("ready", "paused", "degraded", "disabled", "failed") or elapsed >= 120.0:
                self.dialog.start(warm_presets=False)
                self.dialog.listen(self.config.llm.voice_enabled)
                self._advance_startup("wait-asr", "安全检测阶段完成，加载ASR")
        elif self._startup_phase == "wait-asr":
            if self.dialog.snapshot().get("stage") != "准备语音模型" or elapsed >= 30.0:
                self._start_voice_prewarm()
                self._advance_startup("complete", "服务已按顺序启动，自动监听已启用")
                return
        self.root.after(100, self._startup_tick)

    def _start_voice_prewarm(self) -> None:
        if self._prewarm_started:
            return
        self._prewarm_started = True

        def warm() -> None:
            set_current_thread_nice(8)
            # Base vision/audio is ready; warm one current voice before the alert batch.
            warmer=getattr(self.tts,'warm_current_voice',None)
            if warmer:warmer(lambda:self._closing)
            preprocessor=getattr(self.dialog,'preprocessor',None)
            if preprocessor is not None:preprocessor.start()
            for class_id, phrase in self._alert_pairs:
                if self._closing:
                    return
                try:
                    self.alerts.ensure(class_id, phrase)
                except Exception:
                    pass
            cache = getattr(self.dialog, "voice_cache", None)
            if cache is not None and not self._closing:
                cache.warm(lambda: self._closing)

        threading.Thread(target=warm, name="voice-prewarm", daemon=True).start()

    def _start_recognition_writer(self) -> None:
        if self._recognition_thread and self._recognition_thread.is_alive():
            return
        self._recognition_stop.clear()
        self._recognition_thread = threading.Thread(
            target=self._recognition_loop, name="recognition-writer", daemon=True
        )
        self._recognition_thread.start()

    def _queue_recognition(self, event) -> None:
        try:
            self._recognition_queue.put_nowait(dict(event))
            return
        except queue.Full:
            self._recognition_dropped += 1
        # Recognition events are already time-deduplicated. If storage stalls,
        # retain the newest event rather than blocking fresh face geometry.
        try:
            self._recognition_queue.get_nowait()
            self._recognition_queue.task_done()
        except queue.Empty:
            pass
        try:
            self._recognition_queue.put_nowait(dict(event))
        except queue.Full:
            self._recognition_dropped += 1

    def _recognition_loop(self) -> None:
        set_current_thread_nice(5)
        while not self._recognition_stop.is_set() or not self._recognition_queue.empty():
            try:
                event = self._recognition_queue.get(timeout=0.2)
            except queue.Empty:
                continue
            try:
                self._on_recognition(event)
            except Exception:
                self.report_exception("识别事件写入失败")
            finally:
                self._recognition_queue.task_done()

    def apply_config(self) -> None:
        """设置页保存后热应用：重建摄像头与两条链路。"""
        def apply() -> None:
            self.camera.stop()
            self.camera.cfg = self.config.camera
            self.camera.start()
            self.control.stop()
            self.control.config = self.config
            self.control.start()
            self.vision.cfg = self.config.vision
            self.vision.start()
            # 大模型 / 播报：配置变了几秒内生效，不需要重启界面
            self.llm.apply_config(self.config.llm)
            self.tts.apply_config(self.config.tts)
            self.alerts.apply_config(self.config.tts)
            self.dialog.cancel()
            self.dialog.listen(self.config.llm.voice_enabled)
            self._refresh_api_status()
            self.log("配置已热应用（摄像头 / 云台链路 / 语音链路 / 大模型 / 播报）")
        self.run_background("apply-config", apply, "应用配置失败")

    def run_background(self, name: str, action, error_prefix: str = "后台操作失败") -> bool:
        """Run a potentially blocking UI command once, without freezing Tk."""
        with self._background_lock:
            current = self._background.get(name)
            if current is not None and current.is_alive():
                return False

            def worker() -> None:
                try:
                    action()
                except Exception as exc:
                    self._on_error("%s：%s" % (error_prefix, exc))
                finally:
                    with self._background_lock:
                        self._background.pop(name, None)

            thread = threading.Thread(target=worker, name=name, daemon=True)
            self._background[name] = thread
            thread.start()
            return True

    # ---------- 跨线程 ----------
    def post(self, fn: Callable[[], None], critical: bool = False) -> bool:
        """工作线程只投递函数，绝不直接碰 Tk。"""
        try:
            if critical:
                self._queue.put(fn, timeout=0.5)
            else:
                self._queue.put_nowait(fn)
            return True
        except queue.Full:
            self._ui_callbacks_dropped += 1
            return False

    def _from_thread(self, fn: Callable[[str], None]) -> Callable[[str], None]:
        def handler(message: str) -> None:
            self.post(lambda: fn(message))

        return handler

    def log(self, message: str) -> None:
        # 可能被工作线程调用：只写日志，UI 文本由 core.log 的订阅统一投递（避免重复行）
        self.logger.info(message)

    def _append_log(self, line: str) -> None:
        """写日志；连续相同的行合并成"… 重复 N 次"。

        解决的现象：链路/摄像头周期性重试时，同一条消息连着刷满日志面板，
        真正的错误被淹没。
        """
        try:
            text = line.rstrip()
            if text == self._last_log:
                self._repeat += 1
                self.log_text.configure(state="normal")
                self.log_text.delete(self._last_log_index)
                self.log_text.insert(self._last_log_index, "%s  … 重复 %d 次\n" % (text, self._repeat))
                self.log_text.see("end")
                self.log_text.configure(state="disabled")
                return
            self.log_text.configure(state="normal")
            self.log_text.insert("end", text + "\n")
            self._last_log = text
            self._last_log_index = "%d.0" % (int(self.log_text.index("end-1c").split(".")[0]) - 1)
            self._repeat = 1
            limit = self.config.ui.log_lines
            if int(self.log_text.index("end-1c").split(".")[0]) > limit:
                self.log_text.delete("1.0", "%d.0" % (limit // 3))
            self.log_text.see("end")
            self.log_text.configure(state="disabled")
        except Exception:
            pass

    def _on_error(self, message: str) -> None:
        self._errors += 1
        self.logger.warning(message)

    def _on_camera_state(self, state: str) -> None:
        self.post(lambda: self.status_labels["camera"].configure(text="摄像头：%s" % state))

    def report_exception(self, context: str) -> None:
        import traceback

        self.logger.error("%s\n%s", context, traceback.format_exc())

    def _tk_exception(self, exc_type, exc_value, exc_tb) -> None:
        import traceback

        self.logger.error("界面回调异常", exc_info=(exc_type, exc_value, exc_tb))
        self._append_log("[异常] %s: %s" % (exc_type.__name__, exc_value))
        _ = traceback.format_exception(exc_type, exc_value, exc_tb)

    # ---------- 状态栏 ----------
    def _status_tick(self) -> None:
        if self._closing:
            return
        now = time.monotonic()
        # 减去定时器本身的周期，剩下的才是"事件循环被拖住"的滞后
        interval = float(self.config.ui.status_interval_ms)
        self._lag_ms = max(0.0, (now - self._last_tick) * 1000.0 - interval)
        self._lag_samples.append(self._lag_ms)
        self._last_tick = now
        self._refresh_status()
        self.root.after(int(self.config.ui.status_interval_ms), self._status_tick)

    def _drain_ui_queue(self, schedule=False) -> None:
        """Bound callback work so log bursts cannot monopolize the Tk loop."""
        self._queue_tick_id = None
        deadline = time.perf_counter() + 0.006
        processed = 0
        while processed < 64 and time.perf_counter() < deadline:
            try:
                callback = self._queue.get_nowait()
            except queue.Empty:
                break
            try:
                callback()
            except Exception:
                self.report_exception("界面回调失败")
            finally:
                self._queue.task_done()
            processed += 1
        if schedule and not self._closing and self._queue_tick_id is None:
            self._queue_tick_id = self.root.after(8, lambda: self._drain_ui_queue(schedule=True))

    def _on_recognition(self, event) -> None:
        """识别历史落库：截图存 data/snaps，事件写 events（面部管理页按采集时间展示）。

        陌生人要多做一步：确认过的人会在 strangers 里建档（存 512 维特征 + 人脸小图），
        之后同一个人的抓拍只累加 hits，不再新增一条档案。这样"人脸管理/历史"才能按人看。
        """
        frame = event.pop("frame", None)
        vector = event.pop("vector", None)
        descriptor = event.pop("descriptor", "") or ""
        stranger_id = event.get("stranger_id")
        kind = event.get("kind", "unrecognized")
        box = event.pop("box", None)
        snap = None
        face_snap = None
        if frame is not None:
            try:
                snap = self.data.archive(frame, kind)
            except Exception:
                snap = None
            if box is not None:
                try:
                    x, y, w, h = [int(v) for v in box]
                    height, width = frame.shape[:2]
                    pad_w, pad_h = int(w * 0.3), int(h * 0.3)
                    x0, y0 = max(0, x - pad_w), max(0, y - pad_h)
                    x1, y1 = min(width, x + w + pad_w), min(height, y + h + pad_h)
                    face = frame[y0:y1, x0:x1]
                    if getattr(face, "size", 0):
                        face_snap = self.data.archive(face, "%s_face" % (stranger_id or kind))
                except Exception:
                    face_snap = None
        if kind == "stranger" and stranger_id:
            if event.get("new"):
                self.data.add_stranger(
                    stranger_id,
                    vector,
                    (face_snap, snap, snap),
                    description="待核查陌生人",
                    descriptor=descriptor,
                )
            else:
                self.data.touch_stranger(stranger_id, face_snap, float(event.get("score", 0.0)))
        self.data.add_event(
            kind,
            owner_id=event.get("owner_id"),
            name=event.get("name"),
            score=float(event.get("score", 0.0)),
            snap_path=snap,
            stranger_id=stranger_id if kind == "stranger" else None,
        )
        if kind == "owner":
            self.log("识别到住户 %s（%.2f）" % (event.get("name") or event.get("owner_id"), event.get("score", 0.0)))
        elif kind == "stranger":
            self.log("陌生人 %s 已建档/更新（%.2f）" % (stranger_id, event.get("score", 0.0)))

    def _on_audio_level(self, info) -> None:
        """音频线程只更新内存状态，界面按 100ms 轮询读取（不跨线程碰 Tk）。"""
        self._audio_level = info

    def start_audio(self) -> bool:
        """启动麦克风（页面按钮 / 启动时自动）。"""
        ok = self.audio.start()
        if ok:
            self.log("麦克风已启动：%s" % self.audio.device)
        return ok

    def stop_audio(self) -> None:
        self.audio.stop()
        self.log("麦克风已关闭")

    def audio_level(self) -> dict:
        return dict(self._audio_level)

    def perf(self):
        """给状态栏用：预览渲染耗时、事件循环滞后、线程数。"""
        page = self._current
        renderer = getattr(page, "renderer", None)
        preview_ms = getattr(renderer, "last_cost_ms", 0.0) if renderer is not None else 0.0
        return preview_ms, self._lag_ms, len(threading.enumerate())

    def lag_p95(self) -> float:
        values=sorted(self._lag_samples)
        return values[min(len(values)-1,int(len(values)*.95))] if values else 0.0

    def competition_snapshot(self):
        from app.services.competition_health import health_snapshot
        return health_snapshot(self)

    def _refresh_api_status(self):
        try:self._api_configured=bool(self.dialog.client.api_ready())
        except Exception:self._api_configured=False

    def open_competition_health(self):
        win=tk.Toplevel(self.root);win.title('开机检查与比赛状态');win.geometry('850x420')
        rows=ttk.Treeview(win,columns=('item','state','detail'),show='headings',height=11)
        for name,label,width in [('item','检查项',140),('state','状态',110),('detail','说明',550)]:
            rows.heading(name,text=label);rows.column(name,width=width)
        rows.pack(fill='both',expand=True,padx=8,pady=8)
        note=ttk.Label(win,text='',wraplength=820);note.pack(fill='x',padx=8,pady=6)
        def refresh():
            if not win.winfo_exists():return
            result=self.competition_snapshot()
            for item in result['checks']:
                values=(item['item'],item['status'],item['detail'])
                if rows.exists(item['key']):rows.item(item['key'],values=values)
                else:rows.insert('','end',iid=item['key'],values=values)
            note.configure(text=result['mode_note'])
            win.after(1000,refresh)
        refresh()

    def request_attendance_mode(self,enabled):
        """Persist a mode, stop safely, then replace this process after cleanup."""
        if type(enabled) is not bool:raise ValueError('模式应为布尔值')
        if self._closing or self._attendance_mode_pending:return False
        if enabled==bool(getattr(self.config.storage,'attendance_demo_mode',False)):return True
        self._attendance_mode_pending=True
        def change():
            previous=self.config.storage.attendance_demo_mode
            try:
                with self._background_lock:
                    busy=any(name.startswith('attendance-') and name not in
                        ('attendance-mode','attendance-ui-refresh','attendance-group-load') and worker.is_alive()
                        for name,worker in self._background.items())
                if busy:raise ValueError('考勤写入仍在进行，请完成后再切换模式')
                active,_=self.attendance.repository.active()
                if active:raise ValueError('请先结束进行中的考勤，再切换模式')
                self.control.stop_tracking()
                self.dialog.cancel()
                from core.config import CONFIG_WRITE_LOCK
                with CONFIG_WRITE_LOCK:
                    self.config.storage.attendance_demo_mode=enabled
                    try:self.config.save()
                    except Exception:
                        self.config.storage.attendance_demo_mode=previous
                        raise
                def restart():
                    self._restart_requested=True
                    self.close()
                if not self.post(restart,critical=True):
                    with CONFIG_WRITE_LOCK:
                        self.config.storage.attendance_demo_mode=previous;self.config.save()
                    raise RuntimeError('界面退出中，模式切换已撤销')
            except Exception:
                self._attendance_mode_pending=False
                raise
        if not self.run_background('attendance-mode',change,'切换考勤模式失败'):
            self._attendance_mode_pending=False;return False
        return True

    def _status_set(self, key: str, text: str, color=None) -> None:
        """只在内容变化时 configure：VNC 下每次 configure 都是一次 X 往返。"""
        signature = (text, color)
        if self._status_cache.get(key) == signature:
            return
        self._status_cache[key] = signature
        if color is None:
            self.status_labels[key].configure(text=text)
        else:
            self.status_labels[key].configure(text=text, foreground=color)

    def _refresh_status(self) -> None:
        snapshot = self.control.snapshot()
        gimbal = snapshot["gimbal"]
        if gimbal is None:
            self._status_set("gimbal", "云台：未启动", "#b42318")
        else:
            healthy = gimbal["healthy"] and gimbal["state"] == "online"
            # tx_age >= 999 表示"从没发过"，别再显示 999000ms 这种内部哨兵值
            if gimbal["tx_age"] >= 999:
                age_text = "未连接"
            else:
                age_text = "%.0fms 前" % (gimbal["tx_age"] * 1000)
            self._status_set(
                "gimbal",
                "云台：%s %s" % (gimbal["state"], age_text),
                "#1a7f37" if healthy else "#b42318",
            )
        camera = self.camera.stats()
        self._status_set(
            "camera",
            "摄像头：%s %.1ffps" % (camera["state_text"], camera["fps"]),
            "#1a7f37" if camera["state"] == "online" else "#b42318",
        )
        self._status_set("vision", self.vision.summary())
        now = time.monotonic()
        if now - self._last_perf > 1.0:  # 性能行每秒刷一次就够，别跟着 200ms 抖
            self._last_perf = now
            preview_ms, lag_ms, threads = self.perf()
            vision_stats = self.vision.status()
            try:
                _faces,face_age,face_stale,_seq,_shape=self.vision.latest_tracking_sample()
            except Exception:
                face_age,face_stale,_shape=float('inf'),True,(0,0)
            face_valid = (math.isfinite(face_age) and min(_shape) > 0
                          and vision_stats.get('analyzed_frames', 0) > 0
                          and camera.get('frames', 0) > 0 and camera.get('state') == 'online')
            if face_valid:
                self._face_age_samples.append(float(face_age))
            else:
                self._face_age_samples.clear()
            face_values=sorted(self._face_age_samples)
            face_p95=(face_values[min(len(face_values)-1,int(len(face_values)*.95))]
                      if face_values else None)
            face_text="%.0fms" % face_age if face_valid else "--"
            page=self._pages.get("home")
            renderer=getattr(page,"renderer",None)
            tracking_info=snapshot.get("tracking_info") or {}
            self._perf_mirror.publish({
                "schema":1,"updated_monotonic":now,"startup_phase":self._startup_phase,"process_id":os.getpid(),
                "ui_lag_ms":lag_ms,"ui_lag_p95_ms":self.lag_p95(),
                "ui_lag_p50_ms":sorted(self._lag_samples)[len(self._lag_samples)//2] if self._lag_samples else None,
                "ui_lag_samples":len(self._lag_samples),
                "face_age_ms":face_age if face_valid else None,
                "face_age_p95_ms":face_p95,"face_age_samples":len(face_values),
                "face_age_p50_ms":face_values[len(face_values)//2] if face_values else None,
                "face_time_kind":"software_capture_completed_monotonic",
                "face_age_sampling":"latest_result_age_sampled_1Hz",
                "face_result_valid":face_valid,"face_stale":face_stale,
                "camera":camera,"vision":vision_stats,
                "safety":self.safety.status() if self.safety else {"stage":"disabled"},
                "dialog":{key:self.dialog.snapshot().get(key) for key in ('stage','listening','error')},
                "gimbal":gimbal,
                "preview_ms":preview_ms,"preview_dropped":getattr(renderer,"dropped",0),
                "detect_ms":vision_stats["detect_ms"],"detect_fps":vision_stats["detect_fps"],
                "identity_ms":vision_stats.get("identity_ms",0.),
                "identity_dropped":vision_stats.get("identity_dropped",0),
                "control_loop_jitter_p95_ms":tracking_info.get("loop_jitter_p95_ms",0.),
                "tracking":bool(snapshot.get("tracking")),"ui_callbacks_dropped":self._ui_callbacks_dropped,
                "recognition_events_dropped":self._recognition_dropped,"threads":threads,
                "attendance_mode":getattr(self.attendance.repository,'mode','formal'),
                "health":self.competition_snapshot(),
            })
            self._status_set(
                "perf",
                "性能：预览 %.0fms｜检测 %.0fms@%.1fHz｜人脸龄 %s｜滞后 %.0f/P95 %.0fms｜线程 %d"
                % (preview_ms, vision_stats["detect_ms"], vision_stats["detect_fps"],face_text,
                   lag_ms,self.lag_p95(),threads),
            )
        self._status_set(
            "errors", "错误：%d" % self._errors, "#b42318" if self._errors else "#1a7f37"
        )

    # ---------- 关闭 ----------
    def close(self) -> None:
        if self._closing:
            return
        self._closing = True
        # Revoke motion before waiting for audio, model or camera cleanup.
        try:self.control.stop_tracking()
        except Exception:pass
        acceptance=getattr(self,'_acceptance_control',None)
        if acceptance is not None:acceptance.close()
        if hasattr(self, "safety"): self.safety.close()
        self.log("正在退出：停止对话、收音与链路")
        if hasattr(self,'recognition_hints'):self.recognition_hints.stop()
        if hasattr(self,'attendance'):self.attendance.stop()
        self.dialog.stop()
        self.audio.stop()
        self.tts.shutdown()
        try:
            self.control.stop()
        except Exception:
            pass
        try:
            self.vision.stop_analyzer()
        except Exception:
            pass
        try:
            self.camera.stop()
        except Exception:
            pass
        try:
            self._recognition_stop.set()
            if self._recognition_thread and self._recognition_thread.is_alive():
                self._recognition_thread.join(timeout=2.0)
        except Exception:
            pass
        try:
            self.data.stop()
        except Exception:
            pass
        try:
            self._perf_mirror.close()
        except Exception:
            pass
        try:
            self.root.destroy()
        except Exception:
            pass

    def run(self) -> None:
        self.root.mainloop()


def run_headless(config: Config, web_port: Optional[int]) -> int:
    logger = applog.get_logger("guard.headless")
    camera = CameraService(config.camera, on_state=lambda state: logger.info("摄像头 %s", state), on_error=logger.warning)
    vision = VisionService(config.vision, config.root_dir(), on_state=logger.info)
    control = ControlService(config, on_log=logger.info)
    camera.start()
    vision.start()
    control.start()
    server = None
    if web_port:
        from app.services.web import start_web_server

        server = start_web_server(config, camera, control, web_port)
        logger.info("浏览器界面：http://0.0.0.0:%d/", web_port)
    logger.info("headless 模式运行中，Ctrl-C 退出")
    try:
        while True:
            time.sleep(0.5)
    except KeyboardInterrupt:
        logger.info("收到 Ctrl-C")
    finally:
        control.stop()
        camera.stop()
        if server is not None:
            server.shutdown()
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="香橙派安保巡查上位机")
    parser.add_argument("--config", type=Path, default=None, help="config.json 路径")
    parser.add_argument("--headless", action="store_true", help="不创建窗口，只跑服务")
    parser.add_argument("--web", type=int, default=None, metavar="PORT", help="附带浏览器界面端口")
    parser.add_argument("--dry-run", action="store_true", help="串口不真正打开（演示/自测）")
    parser.add_argument("--display", default=None, help="强制指定 DISPLAY，例如 :0")
    parser.add_argument('--track',action='store_true',help='界面就绪后自动开始往复扫描/人脸追踪')
    args = parser.parse_args(argv)

    if args.display:
        os.environ["DISPLAY"] = args.display
    if not args.headless:
        display = ensure_display()
        if not display:
            print("[错误] 没有可用的图形界面（DISPLAY 为空）。可以选择：", file=sys.stderr)
            print("  1) 接 HDMI 显示器直接运行", file=sys.stderr)
            print("  2) 用 x11vnc 挂到 :0：scripts/vnc.sh", file=sys.stderr)
            print("  3) 无桌面模式：python3 app/main.py --headless --web 8000", file=sys.stderr)
            return 2
        print("[信息] 使用 DISPLAY=%s" % display, file=sys.stdout)

    config_path = Path(args.config) if args.config else resolve_default_config()
    try:
        config = Config.load(config_path, base_dir=Path(__file__).resolve().parent.parent)
    except ConfigError as exc:
        applog.setup(Path("logs"))
        applog.get_logger().error("配置错误：%s", exc)
        if not args.headless:
            try:
                messagebox.showerror("配置错误", str(exc))
            except Exception:
                pass
        print("[错误] %s" % exc, file=sys.stderr)
        return 1

    if args.dry_run:
        config.serial.dry_run = True
        print("[信息] dry-run：串口不真正打开，链路仍跑心跳（便于演示界面）")

    logger = applog.setup(config.log_dir())
    applog.install_excepthook(logger)
    if acquire_single_instance(config.log_dir() / "app.lock") is None:
        message = "上位机已在运行（logs/app.lock 被占用），本次不再启动"
        logger.warning(message)
        print("[信息] " + message, file=sys.stderr)
        return 0
    logger.info("启动 %s，配置 %s", APP_TITLE, config.path)
    for warning in config.warnings():
        logger.warning(warning)

    if args.headless:
        return run_headless(config, args.web)

    app = GuardApp(config, args)
    # Temporary local-only test control. No interface exists without opt-in.
    if os.environ.get('GUARD_ACCEPTANCE_SOCKET'):
        from app.services.acceptance import start_acceptance
        app._acceptance_control=start_acceptance(app,os.environ['GUARD_ACCEPTANCE_SOCKET'])
    if args.track:
        def start_requested_tracking():
            if app.control._auto_start_cancelled:return
            link=app.control.gimbal
            frame,age=app.camera.latest_with_age()
            if link is not None and link.ready() and frame is not None and age<.3 and app.vision.ready:
                app.control.start_tracking(app.camera,app.vision)
                app.log('自动扫描/人脸追踪已开始；空格可停止')
            else:app.root.after(500,start_requested_tracking)
        app.root.after(800,start_requested_tracking)
    signal.signal(signal.SIGTERM, lambda *_: app.root.after(0, app.close))
    if hasattr(signal, 'SIGHUP'):
        signal.signal(signal.SIGHUP, lambda *_: app.root.after(0, app.close))
    if args.web:
        from app.services.web import start_web_server

        start_web_server(config, app.camera, app.control, args.web,app=app)
        app.log("浏览器界面：http://0.0.0.0:%d/" % args.web)
    app.run()
    if getattr(app,'_restart_requested',False):
        # exec closes the CLOEXEC instance-lock descriptor. No second GUI is
        # spawned while the old camera/serial owner is still alive.
        argv=[sys.executable,str(Path(__file__).resolve()),'--config',str(config.path.resolve())]
        if args.display:argv+=['--display',args.display]
        if args.web:argv+=['--web',str(args.web)]
        if args.dry_run:argv+=['--dry-run']
        os.execv(sys.executable,argv)
    return 0


if __name__ == "__main__":
    sys.exit(main())
