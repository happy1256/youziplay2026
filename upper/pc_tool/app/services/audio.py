"""USB 麦克风服务：持续收音 + 电平/语音活动检测 + 录音留存 + 可选本地 ASR。

解决的现象：
1) 语音页只有一个串口输入框，麦克风插上以后没人知道有没有在收音；
   现在自动枚举 ALSA 采集设备（板子上摄像头自带声卡，就是最常见的"麦克风"），
   页面上有实时电平条和"说话中/静音"指示。
2) "本地 AI 运行返回"需要真实音频：这里把最近几秒的 PCM 落成 WAV 存到 data/voice/，
   如果装了 vosk/whisper 之类的本地 ASR，就直接转写返回文字；没装则明确提示，
   不做联网调用（板子离线）。

只依赖 numpy + 标准库 + arecord 命令行，不引入新依赖。
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
import time
import wave
from collections import deque
from pathlib import Path
from typing import Callable, List, Optional, Tuple

import numpy as np

SAMPLE_RATE = 16000
CHUNK = 1600  # 100ms @16kHz


def list_capture_devices() -> List[Tuple[str, str]]:
    """枚举 ALSA 采集设备，返回 [(显示名, alsa 设备号)]。"""
    if not shutil.which("arecord"):
        return []
    try:
        output = subprocess.run(
            ["arecord", "-l"], capture_output=True, text=True, timeout=5
        ).stdout
    except Exception:
        return []
    devices = []
    pattern = re.compile(r"^card (\d+): .*device (\d+): (.*)$")
    for line in output.splitlines():
        match = pattern.match(line.strip())
        if match:
            card, dev, name = match.groups()
            devices.append((name.strip(), "hw:%s,%s" % (card, dev)))
    return devices


class AudioMonitor:
    """后台线程读 arecord 的 PCM，实时算电平并缓存最近几秒。"""

    def __init__(
        self,
        device: str = "",
        on_level: Optional[Callable[[dict], None]] = None,
        on_error: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.device = device or ""
        self._on_level = on_level or (lambda info: None)
        self._on_error = on_error or (lambda message: None)
        self._process: Optional[subprocess.Popen] = None
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._buffer = deque(maxlen=SAMPLE_RATE * 12)  # 缓存最近 8 秒
        self._pcm_chunks=deque(maxlen=150)
        self._pcm_sequence=0
        self.provides_asr_pcm=True
        self._level = {"rms": 0.0, "dbfs": -90.0, "peak": 0.0, "speaking": False, "device": ""}
        self.last_error = ""
        self._asr_model = None
        self._asr_dir = ""

    # ---------- 设备 ----------
    def devices(self) -> List[Tuple[str, str]]:
        return list_capture_devices()

    def auto_device(self) -> str:
        """挑一个采集设备。

        优先顺序：配置里指定的 > 名字里带 USB/Camera/Audio 的（摄像头自带麦克风最常见）
        > 其它。板子上还有一个 Ascend NPU 的 capture 设备，它不是麦克风，要排后面。
        """
        if self.device:
            return self.device
        devices = self.devices()

        def rank(item):
            name = item[0].lower()
            if "usb" in name or "camera" in name or "audio" in name:
                return 0
            if "ascend" in name or "npu" in name:
                return 2
            return 1

        devices.sort(key=rank)
        return devices[0][1] if devices else ""

    # ---------- 生命周期 ----------
    @property
    def running(self) -> bool:
        return bool(self._process and self._process.poll() is None)

    def start(self) -> bool:
        if self.running:
            return True
        device = self.auto_device()
        if not device:
            self.last_error = "没有找到麦克风（arecord -l 为空）"
            self._on_error(self.last_error)
            return False
        if not shutil.which("arecord"):
            self.last_error = "系统缺少 arecord（apt install alsa-utils）"
            self._on_error(self.last_error)
            return False
        self._stop.clear()
        with self._lock:
            self._buffer.clear();self._pcm_chunks.clear()
        try:
            self._process = subprocess.Popen(
                ["arecord", "-D", device, "-f", "S16_LE", "-r", str(SAMPLE_RATE), "-c", "1", "-t", "raw", "-"],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                bufsize=0,
            )
        except Exception as exc:
            self.last_error = "启动录音失败：%s" % exc
            self._on_error(self.last_error)
            return False
        self.device = device
        self._thread = threading.Thread(target=self._loop, name="audio", daemon=True)
        self._thread.start()
        return True

    def stop(self) -> None:
        self._stop.set()
        process = self._process
        if process is not None:
            try:
                process.terminate()
                process.wait(timeout=2)
            except Exception:
                try:
                    process.kill()
                except Exception:
                    pass
        self._process = None
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._thread = None

    # ---------- 采集 ----------
    def _loop(self) -> None:
        process = self._process
        if process is None or process.stdout is None:
            return
        from .speech_frontend import SpeechFrontEnd
        frontend=SpeechFrontEnd(SAMPLE_RATE)
        carry=b''
        while not self._stop.is_set():
            while len(carry)<CHUNK*2 and not self._stop.is_set():
                block=process.stdout.read(CHUNK*2-len(carry))
                if not block:
                    if process.poll() is not None:
                        self.last_error="录音进程已退出";self._on_error(self.last_error)
                    return
                carry+=block
            if self._stop.is_set():break
            data,carry=carry[:CHUNK*2],carry[CHUNK*2:]
            samples = np.frombuffer(data, dtype=np.int16)
            asr_pcm,speech_info=frontend.process(data)
            with self._lock:
                self._buffer.extend(samples.tolist())
                self._pcm_sequence+=1
                self._pcm_chunks.append((self._pcm_sequence,time.monotonic(),asr_pcm))
            rms = float(np.sqrt((samples.astype(np.float64) ** 2).mean())) if samples.size else 0.0
            peak = float(np.abs(samples.astype(np.int32)).max()) if samples.size else 0.0
            dbfs = 20.0 * float(np.log10(rms / 32768.0 + 1e-9))
            info = {
                "rms": rms,
                "dbfs": max(-90.0, dbfs),
                "peak": peak,
                "speaking": dbfs > -38.0,   # 约等于安静底噪之上 8dB
                "device": self.device,
                "sequence":self._pcm_sequence,"updated_at":time.monotonic(),
                **speech_info,
            }
            with self._lock:
                self._level = info
            try:
                self._on_level(info)
            except Exception:
                pass

    def level(self) -> dict:
        with self._lock:
            return dict(self._level)

    def pcm_since(self,sequence=None,pre_roll=.35):
        """Read the existing capture ring; no arecord/ALSA handle is opened."""
        with self._lock:
            oldest=self._pcm_chunks[0][0] if self._pcm_chunks else self._pcm_sequence+1
            gap=sequence is not None and sequence<oldest-1
            cutoff=time.monotonic()-pre_roll
            chunks=[(seq,data) for seq,at,data in self._pcm_chunks
                    if (seq>sequence if sequence is not None else at>=cutoff)]
            return self._pcm_sequence,chunks,gap

    # ---------- 录音 ----------
    def save_last(self, seconds: float = 3.0, directory: Optional[Path] = None) -> Optional[Path]:
        """把最近 N 秒的音频写成 WAV（16kHz 单声道），返回文件路径。"""
        with self._lock:
            samples = list(self._buffer)[-int(SAMPLE_RATE * seconds):]
        if len(samples) < SAMPLE_RATE // 2:
            return None
        target_dir = Path(directory) if directory else Path("data") / "voice"
        target_dir.mkdir(parents=True, exist_ok=True)
        path = target_dir / ("clip_%s.wav" % (time.strftime("%Y%m%d_%H%M%S") + "_%d" % time.time_ns()))
        with wave.open(str(path), "wb") as handle:
            handle.setnchannels(1)
            handle.setsampwidth(2)
            handle.setframerate(SAMPLE_RATE)
            handle.writeframes(np.asarray(samples, dtype=np.int16).tobytes())
        return path

    # ---------- 本地 ASR（可选） ----------
    @staticmethod
    def asr_backend() -> str:
        """返回可用的本地 ASR 后端名；没有就返回空字符串。"""
        try:
            import vosk  # type: ignore  # noqa: F401

            return "vosk"
        except Exception:
            pass
        try:
            import whisper  # type: ignore  # noqa: F401

            return "whisper"
        except Exception:
            return ""

    def transcribe(self, path: Path, model_dir: str = "", phrases: Optional[List[str]] = None) -> Tuple[str, str]:
        """本地转写；没有装 ASR 或模型就返回空串 + 说明。

        phrases 不为空时用 vosk 的 grammar（受限词表）——只认这几十条命令，
        准确率比开放词表高得多，也避免"识别出一堆无关的话"。

        关键坑（实测）：vosk 中文小模型是**按字**建词表的，如果 grammar 里直接塞
        "开始巡逻"这种多字词，会整条被 Ignoring word missing in vocabulary 丢掉，
        最后只剩 [unk] → 什么都识别不出。所以这里把每条命令拆成单字去重后再做 grammar，
        识别出来再按"字串包含"去匹配命令（quick_reply_for 已经按短语做子串匹配）。
        """
        backend = self.asr_backend()
        if not backend:
            return "", "未安装本地 ASR（可选：pip install vosk，并下载中文模型后填 asr_model_dir）"
        if backend == "vosk":
            try:
                import vosk  # type: ignore

                vosk.SetLogLevel(-1)
                model_path = str(model_dir or "")
                if not model_path:
                    return "", "vosk 已安装，但没有配置模型目录（设置页 asr_model_dir）"
                if self._asr_model is None or self._asr_dir != model_path:
                    self._asr_model = vosk.Model(model_path)   # 加载要 1~2s，缓存住
                    self._asr_dir = model_path
                grammar = None
                if phrases:
                    chars = sorted({ch for phrase in phrases for ch in str(phrase) if ch.strip()})
                    if chars:
                        grammar = json.dumps(chars, ensure_ascii=False)
                recognizer = (
                    vosk.KaldiRecognizer(self._asr_model, SAMPLE_RATE, grammar)
                    if grammar else vosk.KaldiRecognizer(self._asr_model, SAMPLE_RATE)
                )
                audio = self._read_wav_normalized(path)
                if audio is None:
                    return "", "无法读取音频（需要 16kHz 单声道 PCM）"
                words = []
                step = 4000
                for start in range(0, len(audio), step):
                    if recognizer.AcceptWaveform(audio[start:start + step]):
                        partial = json.loads(recognizer.Result())
                        if partial.get("text"):
                            words.append(str(partial["text"]))
                final = json.loads(recognizer.FinalResult())
                if final.get("text"):
                    words.append(str(final["text"]))
                text = " ".join(words).strip()
                if not text and grammar:
                    # 受限词表可能把非命令词全吞了；退回开放词表再试一次
                    plain = vosk.KaldiRecognizer(self._asr_model, SAMPLE_RATE)
                    words = []
                    for start in range(0, len(audio), step):
                        if plain.AcceptWaveform(audio[start:start + step]):
                            chunk = json.loads(plain.Result()).get("text", "")
                            if chunk:
                                words.append(str(chunk))
                    tail = json.loads(plain.FinalResult()).get("text", "")
                    if tail:
                        words.append(str(tail))
                    text = " ".join(words).strip()
                return text, "vosk"
            except Exception as exc:
                return "", "vosk 转写失败：%s" % exc
        try:
            import whisper  # type: ignore

            model = whisper.load_model("base")
            result = model.transcribe(str(path))
            return str(result.get("text", "")), "whisper"
        except Exception as exc:
            return "", "whisper 转写失败：%s" % exc

    @staticmethod
    def _read_wav_normalized(path: Path) -> Optional[bytes]:
        """读 WAV 并把音量拉齐到约 -20dBFS（小模型对音量很敏感：实测只有 4% 电平的
        录音识别为空，拉到 12% 电平才出字）。返回 int16 小端字节串。"""
        try:
            with wave.open(str(path), "rb") as handle:
                if handle.getframerate() != SAMPLE_RATE or handle.getnchannels() != 1:
                    # 需要 16k 单声道；重采样交给上层（save_last 已经是 16k 单声道）
                    pass
                raw = handle.readframes(handle.getnframes())
        except Exception:
            return None
        if not raw:
            return None
        data = np.frombuffer(raw, dtype=np.int16).astype(np.float32)
        rms = float(np.sqrt(np.mean(data * data))) if data.size else 0.0
        if rms > 1.0:
            target = 0.12 * 32768.0           # 约 -18dBFS
            gain = min(30.0, max(1.0, target / rms))
            data = np.clip(data * gain, -32768, 32767)
        return data.astype(np.int16).tobytes()


import json  # noqa: E402  （放在末尾避免打断文件头注释）
