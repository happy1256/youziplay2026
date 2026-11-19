"""语音播报：espeak-ng 直接把中文说出来，没有就静音降级（绝不阻塞主流程）。

为什么不用 TTS 云服务：板子离线部署，联网调用一旦超时会卡住对话回合。
espeak-ng 是 apt 里的现成包，中文发音一般但零延迟、零依赖。

本机实测（card0 ascend310b 是唯一播放设备，没有 PulseAudio 默认 sink）：
    直接用 espeak-ng 走 ALSA 就能出声，所以这里不碰 pactl，可选 ALSA_DEVICE。
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import threading
import time
from typing import Callable, List, Optional


class Speaker:
    def __init__(
        self,
        voice: str = "cmn",
        speed: int = 165,
        volume: int = 120,
        on_log: Optional[Callable[[str], None]] = None,
        enabled: bool = True,
        engine: str = "espeak-ng",
        alsa_device: str = "",
        max_chars: int = 120,
        interrupt: bool = True,
    ) -> None:
        self.voice = voice or "cmn"
        self.speed = int(speed)
        self.volume = int(volume)
        self.enabled = bool(enabled)
        self.alsa_device = (alsa_device or "").strip()
        self.max_chars = int(max_chars)
        self.interrupt = bool(interrupt)
        self._on_log = on_log or (lambda message: None)
        self._process: Optional[subprocess.Popen] = None
        self._lock = threading.Lock()
        self._queue_thread: Optional[threading.Thread] = None
        self.spoken = 0
        self.failures = 0
        self.last_error = ""
        self.requested_engine = (engine or "").strip()
        self.engine = self._detect_engine(self.requested_engine)

    # ---------------------------------------------------------------- 配置
    def apply_config(self, cfg) -> None:
        """设置页保存后热更新；engine 变了要重新探测。"""
        self.enabled = bool(getattr(cfg, "enabled", True))
        self.voice = getattr(cfg, "voice", self.voice) or "cmn"
        self.speed = int(getattr(cfg, "speed", self.speed))
        self.volume = int(getattr(cfg, "volume", self.volume))
        self.alsa_device = (getattr(cfg, "alsa_device", "") or "").strip()
        self.max_chars = int(getattr(cfg, "max_chars", self.max_chars))
        self.interrupt = bool(getattr(cfg, "interrupt", self.interrupt))
        requested = (getattr(cfg, "engine", "") or "").strip()
        if requested != self.requested_engine:
            self.requested_engine = requested
            self.engine = self._detect_engine(requested)

    @staticmethod
    def _detect_engine(preferred: str = "") -> str:
        """engine 配置优先；配了但没装 → 回落到另一个；都没有 → 空（静音降级）。"""
        candidates: List[str] = []
        if preferred in ("espeak-ng", "espeak"):
            candidates = [preferred] + [name for name in ("espeak-ng", "espeak") if name != preferred]
        else:
            candidates = ["espeak-ng", "espeak"]
        for name in candidates:
            if shutil.which(name):
                return name
        return ""

    def available(self) -> bool:
        return bool(self.enabled and self.engine)

    def status(self) -> str:
        if not self.enabled:
            return "播报已关闭（tts.enabled=false）"
        if not self.engine:
            return "未安装 espeak-ng，静音降级"
        return "%s / %s / %d%%" % (self.engine, self.voice, self.volume)

    # ---------------------------------------------------------------- 播放
    def _command(self, text: str) -> List[str]:
        command = [self.engine, "-v", self.voice, "-s", str(self.speed), "-a", str(self.volume)]
        if self.alsa_device:
            # espeak 的音频后端选择靠环境变量，不是命令行参数
            command = ["env", "AUDIODEV=%s" % self.alsa_device] + command
        return command + [text]

    def say(self, text: str) -> bool:
        """后台说完一句话；默认新的一句打断旧的一句（避免排长队）。"""
        text = (text or "").strip()
        if not text:
            return False
        if not self.enabled:
            return False
        if not self.engine:
            self.failures += 1
            self.last_error = "没有可用的 espeak-ng / espeak"
            return False
        if len(text) > self.max_chars:
            text = text[: self.max_chars] + "…"
        if self.interrupt:
            self.stop()
        with self._lock:
            try:
                self._process = subprocess.Popen(
                    self._command(text),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                self.spoken += 1
                return True
            except Exception as exc:
                self.failures += 1
                self.last_error = str(exc)
                self._on_log("播报失败：%s" % exc)
                return False

    def say_all(self, segments: List[str], gap: float = 0.15) -> int:
        """按顺序播报多段（"开始巡逻"两段输出）；返回真正开口的段数。"""
        items = [seg.strip() for seg in segments if seg and seg.strip()]
        if not items or not self.enabled:
            return 0
        if not self.engine:
            self.failures += len(items)
            self.last_error = "没有可用的 espeak-ng / espeak"
            return 0
        if self._queue_thread is not None and self._queue_thread.is_alive():
            self.stop()
        thread = threading.Thread(
            target=self._speak_queue, args=(items, gap), name="tts-queue", daemon=True
        )
        self._queue_thread = thread
        thread.start()
        return len(items)

    def _speak_queue(self, items: List[str], gap: float) -> None:
        for segment in items:
            with self._lock:
                if self._stop_flag.is_set():
                    return
                try:
                    self._process = subprocess.Popen(
                        self._command(segment),
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    self.spoken += 1
                except Exception as exc:
                    self.failures += 1
                    self.last_error = str(exc)
                    self._on_log("播报失败：%s" % exc)
                    continue
                process = self._process
            timeout = max(2.0, len(segment) / 4.0)
            try:
                process.wait(timeout=timeout)
            except Exception:
                self._terminate(process)
            time.sleep(max(0.0, gap))

    @property
    def _stop_flag(self) -> threading.Event:
        flag = getattr(self, "_stop_event", None)
        if flag is None:
            flag = threading.Event()
            self._stop_event = flag
        return flag

    @staticmethod
    def _terminate(process) -> None:
        if process is None or process.poll() is not None:
            return
        try:
            process.terminate()
            process.wait(timeout=0.3)
        except Exception:
            try:
                process.kill()
            except Exception:
                pass

    def stop(self) -> None:
        self._stop_flag.set()
        with self._lock:
            process = self._process
            self._process = None
        self._terminate(process)
        flag = getattr(self, "_stop_event", None)
        if flag is not None:
            flag.clear()

    # ---------------------------------------------------------------- 自检
    def self_test(self) -> dict:
        """界面按钮：真的放一声，返回可用性与引擎信息（不抛异常）。"""
        info = {
            "enabled": self.enabled,
            "engine": self.engine,
            "requested": self.requested_engine,
            "voice": self.voice,
            "alsa_device": self.alsa_device,
            "spoken": self.spoken,
            "failures": self.failures,
            "last_error": self.last_error,
            "python": sys.executable,
        }
        ok = self.say("语音测试，一二三")
        info["ok"] = bool(ok)
        return info
