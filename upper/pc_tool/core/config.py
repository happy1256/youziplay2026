"""Application configuration. PCA9685 calibration lives in duojikongzhi/config.json."""
from __future__ import annotations

import json
import os
import tempfile
import re
import threading
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

DEFAULT_CONFIG_NAME = "config.json"
ALLOWED_BAUD = (9600, 19200, 38400, 57600, 115200, 230400, 460800, 921600)
CONFIG_WRITE_LOCK=threading.RLock()

# 旧版（扁平）配置里仍然有意义的键 -> 新位置
LEGACY_KEYS: Dict[str, Tuple[str, str]] = {
    "serial_port": ("serial", "gimbal_port"),
    "baudrate": ("serial", "gimbal_baud"),
    "camera_index": ("camera", "index"),
    "camera_width": ("camera", "width"),
    "camera_height": ("camera", "height"),
    "camera_fps": ("camera", "fps"),
    "camera_backend": ("camera", "backend"),
    "model_path": ("vision", "model_path"),
    "detection_width": ("vision", "detection_width"),
    "face_margin": ("vision", "face_margin"),
    "match_threshold": ("vision", "match_threshold"),
    "dedupe_seconds": ("vision", "dedupe_seconds"),
    "tracking_lost_timeout": ("gimbal", "lost_timeout"),
    "tracking_smoothing": ("gimbal", "smoothing"),
    "output_dir": ("storage", "output_dir"),
    "gimbal_enabled": ("serial", "gimbal_enabled"),
}
# PCA9685 / TCP 时代的字段：迁移时明确丢弃，避免把 20..160 度这种错量程带进来
LEGACY_DROP = (
    "transport", "tcp_host", "tcp_port", "i2c_bus", "pca9685_address", "servo_frequency",
    "pan_channel", "tilt_channel", "pan_min", "pan_max", "tilt_min", "tilt_max",
    "pan_center", "tilt_center", "servo_min_pulse", "servo_max_pulse",
    "pan_kp", "pan_ki", "pan_kd", "tilt_kp", "tilt_ki", "tilt_kd", "max_step_deg",
    "pan_invert", "tilt_invert", "pid_deadband", "derivative_filter", "servo_update_hz",
    "auto_pid", "camera_source", "scan_fps", "gimbal_dry_run", "ai_enabled",
    "ai_model_path", "ai_context", "ai_threads", "ai_timeout_seconds",
)


class ConfigError(ValueError):
    """配置非法，启动时应直接提示用户而不是带着错值跑。"""


@dataclass
class SerialConfig:
    # 实测：下位机是 1a86:55d4 CH343（CDC-ACM），真身是 /dev/ttyACM0；
    # 写 /dev/ttyUSB0 会永远 "could not open port"。默认走 by-id 软链，拔插也不会变。
    gimbal_port: str = "/dev/serial/by-id/usb-1a86_USB_Single_Serial_5CF0015616-if00"
    gimbal_baud: int = 115200
    gimbal_enabled: bool = True
    # 端口不存在时按 VID/PID 与 USB 描述自动挑一个（by-id 软链换了也能连上）
    gimbal_auto_scan: bool = True
    # 允许自动探测认领的 USB 设备白名单（substring 大小写不敏感）
    gimbal_scan_hints: str = "1a86,CH34,CH343,ttyACM,STM32,USART"
    voice_port: str = ""
    voice_baud: int = 115200
    voice_enabled: bool = False
    # 语音模块走 USB 串口：插上就自动扫描/自动试连，不用手填端口
    voice_auto_scan: bool = True
    # USB 麦克风（摄像头自带声卡）录音：留空则自动挑第一个采集设备
    mic_device: str = ""
    # 本地 ASR 模型目录（可选，装了 vosk 才生效）
    asr_model_dir: str = ""
    dry_run: bool = False

    def validate(self) -> None:
        if self.gimbal_enabled and not self.gimbal_port.strip() and not self.gimbal_auto_scan:
            raise ConfigError(
                "serial.gimbal_port 为空且关闭了自动探测：C30D 串口必须填写，"
                "例如 /dev/serial/by-id/usb-1a86_..."
            )
        if self.gimbal_enabled and self.gimbal_baud != 115200:
            raise ConfigError("当前 C30D UART3 固件要求 115200 波特率")
        if self.voice_enabled and not self.voice_port.strip() and not self.voice_auto_scan:
            raise ConfigError(
                "serial.voice_enabled=true 但 serial.voice_port 为空（未开自动扫描时端口必填）"
            )
        for name in ("gimbal_baud", "voice_baud"):
            value = getattr(self, name)
            if not isinstance(value, int) or value not in ALLOWED_BAUD:
                raise ConfigError("serial.%s=%r 不是常用波特率 %s" % (name, value, ALLOWED_BAUD))
        if (
            self.voice_enabled
            and self.gimbal_enabled
            and self.voice_port.strip()
            and self.voice_port.strip() == self.gimbal_port.strip()
        ):
            raise ConfigError(
                "语音模块与云台不能共用同一个串口：%s（两条链路帧格式不同）" % self.gimbal_port
            )


@dataclass
class CameraConfig:
    index: int = 0
    # 配置后固定使用 udev 稳定软链；暂时拔出时等待同一设备重新出现。
    device: str = ""
    width: int = 640
    height: int = 480
    # 实测（v4l2-ctl --list-formats-ext）：这台 UVC 摄像头**所有格式所有分辨率**
    # 都只有 30.000fps 一个档（Interval Discrete 0.033s），物理上给不出 60fps。
    # 配置里填 60 不会报错，只是驱动会退回 30；实际生效值显示在状态栏与 camera.stats()。
    fps: int = 30
    backend: str = "v4l2"
    # 像素格式：同一份枚举里 YUYV 在 720p 只有 10fps、1080p 只有 5fps，
    # 而 MJPG 全分辨率都是 30fps —— 所以默认走 MJPG（留空则不动驱动默认值）。
    fourcc: str = "MJPG"
    preview_width: int = 640
    preview_height: int = 360
    # 以下参数用于"掉线自愈"：画面停滞多久判 stale、连续失败几次做硬复位、重开退避上限
    stale_after_ms: int = 2000
    read_timeout_ms: int = 1000
    fail_before_reset: int = 10
    # 连续失败到该次数后显示 error，但仍按 reopen_backoff_max 低频重试。
    max_reopen_failures: int = 5
    reopen_backoff_min: float = 0.5
    reopen_backoff_max: float = 8.0

    def validate(self) -> None:
        if self.index < 0:
            raise ConfigError("camera.index 不能为负数")
        if self.device and not self.device.startswith("/dev/"):
            raise ConfigError("camera.device 应为空或 /dev/ 下的设备路径")
        if not (160 <= self.width <= 4096) or not (120 <= self.height <= 4096):
            raise ConfigError("camera 分辨率越界：%dx%d" % (self.width, self.height))
        if not (1 <= self.fps <= 120):
            raise ConfigError("camera.fps 应在 1~120，当前 %s" % self.fps)
        if self.fourcc and len(self.fourcc) != 4:
            raise ConfigError("camera.fourcc 必须是 4 个字符（如 MJPG / YUYV），或留空")
        if self.backend not in ("v4l2", "any"):
            raise ConfigError("camera.backend 只支持 v4l2 / any")
        if self.preview_width < 160 or self.preview_height < 120:
            raise ConfigError("camera 预览尺寸过小")
        if self.stale_after_ms < 500:
            raise ConfigError("camera.stale_after_ms 太小（>=500），否则正常光照波动会被误判掉线")
        if self.read_timeout_ms < 200:
            raise ConfigError("camera.read_timeout_ms 太小（>=200）")
        if self.fail_before_reset < 3:
            raise ConfigError("camera.fail_before_reset 太小（>=3）")
        if not (0.1 <= self.reopen_backoff_min <= 10):
            raise ConfigError("camera.reopen_backoff_min 应在 0.1~10")
        if self.reopen_backoff_max < self.reopen_backoff_min:
            raise ConfigError("camera.reopen_backoff_max 不能小于 reopen_backoff_min")


@dataclass
class VisionConfig:
    model_path: str = "models/w600k_r50.onnx"
    detection_width: int = 320
    face_margin: float = 1.5
    match_threshold: float = 0.45
    dedupe_seconds: float = 8.0
    probe_npu: bool = True
    detect_fps: float = 10.0
    detect_max_age_ms: int = 300
    recognition_period_ms: int = 500
    max_faces: int = 3
    min_face_size: int = 22
    min_neighbors: int = 2
    scale_factor: float = 1.12
    profile_scan: bool = True
    profile_min_neighbors: int = 2
    profile_scale_factor: float = 1.15
    profile_min_face_size: int = 12
    profile_clahe: bool = True
    profile_tracker: bool = False
    profile_tracker_frames: int = 5
    # 侧脸检测在降采样后的宽度上跑：160 宽 44.9ms、128 宽 26.0ms、112 宽 19.6ms（双跑，实测）
    profile_width: int = 112
    # 侧脸隔帧跑：侧脸状态持续几百毫秒，每 2 帧跑一次足够；无人脸时仍强制跑
    profile_interval: int = 2
    # 正脸 ROI 跟踪：锁定目标后只在上次框外扩 80% 的 ROI 里找，每 6 帧插一次全帧。
    # 实测把每帧耗时从 262ms 降到 76ms（recall 1.00 保持）
    frontal_roi: bool = True
    frontal_roi_pad: float = 0.8
    frontal_full_interval: int = 6
    frontal_lost_frames: int = 2
    rotation_scan: bool = True
    rotation_width: int = 256
    rotation_budget_ms: int = 45
    nms_threshold: float = 0.3
    embed_backend: str = "fallback"
    smooth_frames: int = 5
    # 降级（HOG）特征的命中阈值。旧值 0.32 会把"任何有脸的人"都判成唯一住户：
    # HOG v3 标定后异人余弦 p99=0.51、同人 p10=0.62，所以 0.65 才是分界线
    fallback_threshold: float = 0.65
    # 相对间隔：第一名必须比第二名高这么多才算"认出"，否则按"认不出"处理
    match_margin: float = 0.06
    # 陌生人聚类阈值：与已有陌生人档案的余弦超过它就算同一个人，不重复建档
    stranger_threshold: float = 0.60
    stranger_cluster_frames: int = 3
    # HOG 平均脸参考向量（scripts/calib_hog_reference.py 产出），缺失会自动退化
    hog_reference_path: str = "models/hog_v3_ref.npy"

    def validate(self) -> None:
        if not (200 <= self.detection_width <= 1920):
            raise ConfigError("vision.detection_width 应在 200~1920")
        if not 160<=self.rotation_width<=480 or not 10<=self.rotation_budget_ms<=150:
            raise ConfigError('旋转检测宽度160～480、预算10～150ms')
        if not (1.0 <= self.detect_fps <= 30.0):
            raise ConfigError("vision.detect_fps 应在 1~30")
        if not (100 <= self.detect_max_age_ms <= 2000):
            raise ConfigError("vision.detect_max_age_ms 应在 100~2000")
        if not (100 <= self.recognition_period_ms <= 5000):
            raise ConfigError("vision.recognition_period_ms 应在 100~5000")
        if not (1 <= self.max_faces <= 10):
            raise ConfigError("vision.max_faces 应在 1~10")
        if not (12 <= self.min_face_size <= 120):
            raise ConfigError("vision.min_face_size 应在 12~120")
        if not (2 <= self.min_neighbors <= 6):
            raise ConfigError("vision.min_neighbors 应在 2~6")
        if not (1.02 <= self.scale_factor <= 1.3):
            raise ConfigError("vision.scale_factor 应在 1.02~1.3")
        if not (1 <= self.profile_min_neighbors <= 6):
            raise ConfigError("vision.profile_min_neighbors 应在 1~6")
        if not (1.02 <= self.profile_scale_factor <= 1.3):
            raise ConfigError("vision.profile_scale_factor 应在 1.02~1.3")
        if not (8 <= self.profile_min_face_size <= 120):
            raise ConfigError("vision.profile_min_face_size 应在 8~120")
        if not (0.1 <= self.nms_threshold <= 0.9):
            raise ConfigError("vision.nms_threshold 应在 0.1~0.9")
        if self.embed_backend not in ("onnx-cpu", "onnx-ascend", "om-acl", "fallback"):
            raise ConfigError("vision.embed_backend 只能是 onnx-cpu/onnx-ascend/om-acl/fallback")
        if not (1 <= self.smooth_frames <= 30):
            raise ConfigError("vision.smooth_frames 应在 1~30")
        if not (0.0 < self.fallback_threshold <= 1.0):
            raise ConfigError("vision.fallback_threshold 应在 (0,1]")
        if not (0.0 < self.match_threshold <= 1.0):
            raise ConfigError("vision.match_threshold 应在 (0,1]")
        if not (0.0 <= self.match_margin <= 0.3):
            raise ConfigError("vision.match_margin 应在 0~0.3")
        if not (0.0 < self.stranger_threshold <= 1.0):
            raise ConfigError("vision.stranger_threshold 应在 (0,1]")
        if not (1 <= self.stranger_cluster_frames <= 30):
            raise ConfigError("vision.stranger_cluster_frames 应在 1~30")
        if not (1.0 <= self.face_margin <= 3.0):
            raise ConfigError("vision.face_margin 应在 1.0~3.0")
        if self.dedupe_seconds < 0:
            raise ConfigError("vision.dedupe_seconds 不能为负")
        if not (1 <= self.profile_tracker_frames <= 60):
            raise ConfigError("vision.profile_tracker_frames 应在 1~60")
        if not (64 <= self.profile_width <= 640):
            raise ConfigError("vision.profile_width 应在 64~640")
        if not (1 <= self.profile_interval <= 30):
            raise ConfigError("vision.profile_interval 应在 1~30")
        if not (0.1 <= self.frontal_roi_pad <= 3.0):
            raise ConfigError("vision.frontal_roi_pad 应在 0.1~3")
        if not (1 <= self.frontal_full_interval <= 120):
            raise ConfigError("vision.frontal_full_interval 应在 1~120")
        if not (1 <= self.frontal_lost_frames <= 30):
            raise ConfigError("vision.frontal_lost_frames 应在 1~30")


@dataclass
class GimbalConfig:
    """C30D 串口和视觉目标参数；PID/像素角度换算由固件执行。"""

    enabled: bool = True
    pca_config_path: str = "../duojikongzhi/config.json"

    pan_min: float = -90.0
    pan_max: float = 90.0
    tilt_min: float = -30.0
    tilt_max: float = 30.0
    step_deg: float = 3.0            # 固件每 20ms 最多 3°，仅用于界面提示与限速校验
    heartbeat_hz: float = 10.0       # 必须显著高于 1/(300ms)，否则会触发下位机超时冻结
    link_timeout_ms: int = 300
    kp: float = 6.0
    ki: float = 0.6
    kd: float = 1.2
    deadzone: float = 0.06
    pan_sign: float = 1.0
    tilt_sign: float = 1.0
    smoothing: float = 0.8
    lost_timeout: float = 0.8
    target_x: float = 0.50
    target_y: float = 0.50
    tolerance_x: float = 0.05
    tolerance_y: float = 0.05
    jog_step_deg: float = 5.0
    tracking_hz: float = 20.0
    deg_per_px: float = 0.1
    # 前馈比例（0~1）：按几何换算直接补一部分角，PID 只补残差；0 退回纯 PID
    feedforward: float = 0.5
    visual_pan_kp: float = 1.10
    visual_pan_ki: float = 0.05
    visual_pan_kd: float = 0.12
    visual_tilt_kp: float = 1.10
    visual_tilt_ki: float = 0.05
    visual_tilt_kd: float = 0.12
    # Firmware 1.22 frame-gated microstep calibration.  Four directions are
    # independent because continuous servos have asymmetric dead zones.
    micro_pan_pos_us: int = 52
    micro_pan_neg_us: int = 52
    micro_tilt_pos_us: int = 52
    micro_tilt_neg_us: int = 52
    microstep_deg: float = 0.40

    def validate(self) -> None:
        if not isinstance(self.enabled, bool):
            raise ConfigError("gimbal.enabled 必须为布尔值")
        for axis in ('pan','tilt'):
            for term,maximum in (('kp',5.),('ki',1.),('kd',1.)):
                value=getattr(self,'visual_'+axis+'_'+term)
                if not 0<=value<=maximum:
                    raise ConfigError('视觉PID超出允许范围: '+axis+' '+term)
        for name in ('micro_pan_pos_us','micro_pan_neg_us','micro_tilt_pos_us','micro_tilt_neg_us'):
            value=getattr(self,name)
            if not isinstance(value,int) or not 0<=value<=60:
                raise ConfigError('gimbal.%s 应为0~60us整数' % name)
        if not 0.01<=self.microstep_deg<=2.0:
            raise ConfigError('gimbal.microstep_deg 应在0.01~2.00度')
        if not (self.pan_min < self.pan_max):
            raise ConfigError("gimbal.pan_min 必须小于 pan_max")
        if not (self.tilt_min < self.tilt_max):
            raise ConfigError("gimbal.tilt_min 必须小于 tilt_max")
        if self.pan_min < -90.0 or self.pan_max > 90.0:
            raise ConfigError("水平轴相对角度应在 ±90°内，配置值越界")
        if self.tilt_min < -45.0 or self.tilt_max > 60.0:
            raise ConfigError("俯仰轴相对角度应在 -45~+60°内，配置值越界")
        if not (8.0 <= self.heartbeat_hz <= 50.0):
            raise ConfigError("gimbal.heartbeat_hz 应在 8~50，保证300ms超时前至少两次发送")
        if self.link_timeout_ms != 300:
            raise ConfigError("gimbal.link_timeout_ms 必须与当前固件一致：300ms")
        if not (1.0 <= self.tracking_hz <= 50.0):
            raise ConfigError("gimbal.tracking_hz 应在 1~50")
        if not (0.0 <= self.deadzone <= 1.0):
            raise ConfigError("gimbal.deadzone 应在 0~1")
        for name in ("target_x", "target_y", "tolerance_x", "tolerance_y"):
            value = getattr(self, name)
            if not 0.0 <= value <= 1.0:
                raise ConfigError("gimbal.%s 应在 0~1" % name)
        if self.tolerance_x == 0.0 or self.tolerance_y == 0.0:
            raise ConfigError("gimbal.tolerance_x / tolerance_y 必须大于 0")
        if self.jog_step_deg <= 0:
            raise ConfigError("gimbal.jog_step_deg 必须大于 0")
        if abs(self.pan_sign) != 1.0 or abs(self.tilt_sign) != 1.0:
            raise ConfigError("gimbal.pan_sign / tilt_sign 只能是 1 或 -1")
        if not (1e-4 <= self.deg_per_px <= 10.0):
            raise ConfigError("gimbal.deg_per_px 应在 1e-4~10")
        if not (0.0 <= self.feedforward <= 1.0):
            raise ConfigError("gimbal.feedforward 应在 0~1")
        if not (0.1 <= self.step_deg <= 20.0):
            raise ConfigError("gimbal.step_deg 应在 0.1~20")


@dataclass
class LlmConfig:
    asr_endpoint: str = "http://127.0.0.1:8178/inference"
    asr_backend: str = "vosk"
    asr_en_model_dir: str = "models/vosk-en"
    asr_language: str = "auto"
    voice_enabled: bool = True
    vad_threshold_dbfs: float = -32.0
    wake_phrases: str = "你好小杨,在吗杨,小杨在没"
    wake_window_seconds: float = 12.0
    require_wake_word: bool = True
    """本地大模型对话（llama.cpp / ollama 二选一，自动探测）。"""

    enabled: bool = True
    # 留空=自动探测；也可填 http://127.0.0.1:8080/v1/chat/completions
    endpoint: str = ""
    model: str = ""
    system_prompt: str = ""
    # DeepSeek API is opt-in; credentials are never stored in this JSON.
    api_enabled: bool = False
    api_only: bool = False  # Deployed/factory configs pin this robot to DeepSeek.
    api_endpoint: str = "https://api.deepseek.com/chat/completions"
    api_model: str = "deepseek-flash"
    api_key_env: str = "DEEPSEEK_API_KEY"
    api_key_file: str = "secrets/deepseek_api_key.txt"
    api_timeout: float = 30.0
    api_allow_images: bool = False
    api_fallback_local: bool = True
    api_thinking: bool = True
    # Keep explicit thinking available; deployed voice mode uses it for complex requests.
    api_auto_thinking: bool = False
    business_tools_enabled: bool = False
    qwen_preprocess_enabled: bool = False
    qwen_preprocess_endpoint: str = 'http://127.0.0.1:8081'
    api_reasoning_effort: str = 'low'
    api_max_tokens: int = 2048
    auto_api_questions: bool = False
    local_fallback_api: bool = True
    local_timeout_seconds: float = 20.0
    local_thinking: bool = True
    local_thinking_budget: int = 32
    local_max_chars: int = 40
    local_max_sentences: int = 2
    local_max_tokens: int = 160
    local_history_turns: int = 3
    local_history_max_chars: int = 384
    history_turns: int = 8
    api_history_max_chars: int = 1600
    stream_asr: bool = True
    preset_file: str = 'dialog_presets.json'
    mood_path: str = "data/dialog-mood.json"
    regular_max_chars: int = 50
    thinking_max_chars: int = 80
    timeout: float = 60.0
    max_tokens: int = 160
    # 说话就自动开录、静音 N 秒后结束一句话
    # 说完后尽快提交；500ms 能保留自然停顿，同时比默认900ms少约400ms等待。
    vad_silence_ms: int = 500
    # 识别到内容就交给模型思考，不需要点按钮
    auto_think: bool = True

    def validate(self) -> None:
        if not (10 <= self.regular_max_chars <= 50 and self.regular_max_chars <= self.thinking_max_chars <= 80):
            raise ConfigError("对话字数应为日常10～50字，思考不超过80字")
        if not 5 <= self.api_timeout <= 120:
            raise ConfigError("API 超时应在5～120秒")
        if not 3 <= self.local_timeout_seconds <= 60:
            raise ConfigError("本地模型超时应在3～60秒")
        for value,low,high in ((self.local_max_chars,10,50),(self.local_max_tokens,8,512),
                               (self.local_history_turns,0,8),(self.local_history_max_chars,0,2048),
                               (self.local_max_sentences,1,3),(self.history_turns,1,16),
                               (self.api_history_max_chars,64,8192),(self.local_thinking_budget,0,128)):
            if type(value) is not int or not low<=value<=high:
                raise ConfigError('本地对话输出或历史预算超出范围')
        if self.local_thinking and not self.api_only and self.local_max_tokens < self.local_thinking_budget+32:
            raise ConfigError('本地token预算需要为思考后的最终回答预留至少32个token')
        if self.api_reasoning_effort not in ('low','high','max'):
            raise ConfigError('DeepSeek思考强度应为low/high/max')
        if type(self.api_max_tokens) is not int or not 512<=self.api_max_tokens<=16384:
            raise ConfigError('DeepSeek token预算应在512～16384')
        for value in (self.business_tools_enabled,self.qwen_preprocess_enabled,self.api_thinking,self.api_auto_thinking,self.api_only,self.local_thinking,self.auto_api_questions,self.local_fallback_api,
                      self.stream_asr,self.require_wake_word):
            if type(value) is not bool:raise ConfigError('对话开关必须为true/false')
        if self.api_key_env and not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', self.api_key_env):
            raise ConfigError("API 密钥环境变量名无效")
        if not -75 <= self.vad_threshold_dbfs <= -10:
            raise ConfigError("VAD 电平阈值应在 -75～-10 dBFS")
        if self.asr_language not in ('auto','zh','en'):
            raise ConfigError("识别语言应为 auto / zh / en")
        if self.asr_backend not in ('vosk','whisper'):
            raise ConfigError("识别后端应为 vosk / whisper")
        if not self.wake_phrases.strip():
            raise ConfigError("llm.wake_phrases 不能为空")
        if not (3.0 <= self.wake_window_seconds <= 60.0):
            raise ConfigError("llm.wake_window_seconds 应在 3~60 秒")
        if not (5.0 <= self.timeout <= 300.0):
            raise ConfigError("llm.timeout 应在 5~300 秒")
        if not (32 <= self.max_tokens <= 2048):
            raise ConfigError("llm.max_tokens 应在 32~2048")
        if not (200 <= self.vad_silence_ms <= 5000):
            raise ConfigError("llm.vad_silence_ms 应在 200~5000")


@dataclass
class TtsConfig:
    """语音播报：Piper 神经女声优先，eSpeak 作为离线回退。"""

    enabled: bool = True
    engine: str = "espeak-ng"
    voice: str = "cmn"
    speed: int = 165
    volume: int = 120
    # 播报走 ALSA 直连（pactl 在这块板子上没有默认 sink）：留空=让 espeak 自己挑
    alsa_device: str = ""
    # 一句话超过这个字数就截断，避免界面/串口被长文本拖住
    max_chars: int = 120
    # 新一句是否打断旧一句
    interrupt: bool = True
    piper_endpoint: str = "http://127.0.0.1:8179"
    piper_length_scale: float = 1.25
    piper_voice: str = 'auto'
    piper_speaker_id: int = 0
    recognition_hints_enabled: bool = False
    recognition_hint_interval_seconds: float = 120.
    rvc_enabled: bool = True
    rvc_endpoint: str = "http://127.0.0.1:8180"
    thinking_audio_path: str = "models/rvc/thinking-naxida.wav"

    def validate(self) -> None:
        if self.engine not in ("piper", "espeak-ng", "espeak", ""):
            raise ConfigError("tts.engine 只能是 piper / espeak-ng / espeak / 空")
        if not (80 <= self.speed <= 450):
            raise ConfigError("tts.speed 应在 80~450")
        if not (0 <= self.volume <= 200):
            raise ConfigError("tts.volume 应在 0~200")
        if not (8 <= self.max_chars <= 1000):
            raise ConfigError("tts.max_chars 应在 8~1000")
        if not (0.5 <= self.piper_length_scale <= 2.5):
            raise ConfigError("tts.piper_length_scale 应在 0.5~2.5")
        if (not isinstance(self.piper_voice,str) or not self.piper_voice or len(self.piper_voice)>200
                or self.piper_voice in ('.','..') or any(c in self.piper_voice for c in ('/','\\','\0'))):
            raise ConfigError('请选择有效的Piper音色名称')
        if type(self.piper_speaker_id) is not int or not 0<=self.piper_speaker_id<=10000:
            raise ConfigError('Piper说话人编号应在0～10000')
        if type(self.recognition_hints_enabled) is not bool:raise ConfigError('语音识别提示开关必须为布尔值')
        if not 60<=self.recognition_hint_interval_seconds<=3600:raise ConfigError('识别语音提示间隔应为60～3600秒')


@dataclass
class UiConfig:
    font_size: int = 13
    window_width: int = 1180
    window_height: int = 760
    log_lines: int = 300
    status_interval_ms: int = 200
    # 预览渲染上限：实测每帧新建 Tk 图像 37.8ms，复用+paste 4.3ms；再压尺寸和帧率才稳
    preview_max_width: int = 640
    preview_max_height: int = 480
    preview_fps: float = 20.0
    preview_enabled: bool = True
    # 渲染像素预算：超过就按比例缩小渲染（不放大显示，实测 Tk zoom 要 20ms）
    preview_budget_pixels: int = 200000
    # fill=裁边铺满（默认，无黑边）/ fit=等比留边 / stretch=拉伸
    preview_fit: str = "fill"
    show_boxes: bool = True
    show_names: bool = True
    only_largest_face: bool = False

    def validate(self) -> None:
        if not (8 <= self.font_size <= 32):
            raise ConfigError("ui.font_size 应在 8~32")
        if self.window_width < 900 or self.window_height < 600:
            raise ConfigError("ui 窗口尺寸过小，界面会显示不全")
        if not (160 <= self.preview_max_width <= 1920):
            raise ConfigError("ui.preview_max_width 应在 160~1920")
        if not (120 <= self.preview_max_height <= 1080):
            raise ConfigError("ui.preview_max_height 应在 120~1080")
        if not (1.0 <= self.preview_fps <= 30.0):
            raise ConfigError("ui.preview_fps 应在 1~30")
        if not (50000 <= self.preview_budget_pixels <= 2000000):
            raise ConfigError("ui.preview_budget_pixels 应在 50000~2000000")
        if self.preview_fit not in ("fill", "fit", "stretch"):
            raise ConfigError("ui.preview_fit 只能是 fill / fit / stretch")


@dataclass
class StorageConfig:
    output_dir: str = "data"
    log_dir: str = "logs"
    retention_days: int = 30
    attendance_demo_mode: bool = False

    def validate(self) -> None:
        if type(self.attendance_demo_mode) is not bool:
            raise ConfigError("storage.attendance_demo_mode 应为布尔值")
        if not self.output_dir.strip():
            raise ConfigError("storage.output_dir 为空")
        if not (7 <= self.retention_days <= 365):
            raise ConfigError("storage.retention_days 应在 7~365 天")


@dataclass
class Config:
    serial: SerialConfig = field(default_factory=SerialConfig)
    camera: CameraConfig = field(default_factory=CameraConfig)
    vision: VisionConfig = field(default_factory=VisionConfig)
    gimbal: GimbalConfig = field(default_factory=GimbalConfig)
    llm: LlmConfig = field(default_factory=LlmConfig)
    tts: TtsConfig = field(default_factory=TtsConfig)
    ui: UiConfig = field(default_factory=UiConfig)
    storage: StorageConfig = field(default_factory=StorageConfig)
    path: Optional[Path] = field(default=None, repr=False, compare=False)
    # 数据/日志/模型的相对路径基准：入口脚本传入工程根目录，避免落进 core/ 里
    base_dir: Optional[Path] = field(default=None, repr=False, compare=False)

    # ---------- 载入 / 保存 ----------
    @classmethod
    def load(cls, path: Path, base_dir: Optional[Path] = None) -> "Config":
        path = Path(path)
        base_dir = Path(base_dir) if base_dir is not None else None
        if not path.exists():
            config = cls()
            config.path = path
            config.base_dir = base_dir
            config.save()
            return config
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ConfigError("%s 不是合法 JSON：%s" % (path, exc))
        config = cls.from_dict(raw)
        config.path = path
        config.base_dir = base_dir
        return config

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "Config":
        data = _migrate(raw)
        config = cls(
            serial=_build(SerialConfig, data.get("serial", {})),
            camera=_build(CameraConfig, data.get("camera", {})),
            vision=_build(VisionConfig, data.get("vision", {})),
            gimbal=_build(GimbalConfig, data.get("gimbal", {})),
            llm=_build(LlmConfig, data.get("llm", {})),
            tts=_build(TtsConfig, data.get("tts", {})),
            ui=_build(UiConfig, data.get("ui", {})),
            storage=_build(StorageConfig, data.get("storage", {})),
        )
        config.validate()
        return config

    def to_dict(self) -> Dict[str, Any]:
        return {
            "serial": asdict(self.serial),
            "camera": asdict(self.camera),
            "vision": asdict(self.vision),
            "gimbal": asdict(self.gimbal),
            "llm": asdict(self.llm),
            "tts": asdict(self.tts),
            "ui": asdict(self.ui),
            "storage": asdict(self.storage),
        }

    def save(self, path: Optional[Path] = None) -> Path:
        with CONFIG_WRITE_LOCK:return self._save(path)

    def _save(self, path: Optional[Path] = None) -> Path:
        target = Path(path or self.path or DEFAULT_CONFIG_NAME)
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary=None
        try:
            with tempfile.NamedTemporaryFile(mode='w',encoding='utf-8',dir=target.parent,
                    prefix=target.name+'.save-',suffix='.tmp',delete=False) as output:
                temporary=Path(output.name)
                output.write(json.dumps(self.to_dict(),ensure_ascii=False,indent=2)+'\n')
                output.flush();os.fsync(output.fileno())
            os.replace(temporary,target);temporary=None
        finally:
            if temporary is not None:temporary.unlink(missing_ok=True)
        self.path = target
        return target

    # ---------- 校验 / 路径 ----------
    def validate(self) -> "Config":
        for name in ("serial", "camera", "vision", "gimbal", "llm", "tts", "ui", "storage"):
            getattr(self, name).validate()
        return self

    def root_dir(self) -> Path:
        if self.base_dir is not None:
            return Path(self.base_dir)
        return Path(self.path).parent if self.path else Path.cwd()

    def output_dir(self) -> Path:
        return _abs(self.root_dir(), self.storage.output_dir)

    def log_dir(self) -> Path:
        return _abs(self.root_dir(), self.storage.log_dir)

    def model_path(self) -> Path:
        return _abs(self.root_dir(), self.vision.model_path)

    def warnings(self) -> List[str]:
        """不阻断启动、但值得在界面上提示的问题。"""
        issues = []
        if not self.model_path().exists():
            issues.append("未找到人脸模型 %s，将使用本地特征降级模式" % self.vision.model_path)
        if self.gimbal.enabled and self.serial.gimbal_enabled and not Path(self.serial.gimbal_port).exists():
            issues.append("C30D 串口 %s 当前不存在，请连接 UART3 Type-C" % self.serial.gimbal_port)
        if self.serial.voice_enabled and not Path(self.serial.voice_port).exists():
            issues.append("语音串口 %s 当前不存在" % self.serial.voice_port)
        return issues


def _abs(base: Path, value: str) -> Path:
    candidate = Path(value).expanduser()
    return candidate if candidate.is_absolute() else (base / candidate)


def _build(section_cls, data: Dict[str, Any]):
    known = {f.name for f in fields(section_cls)}
    kwargs = {key: value for key, value in data.items() if key in known}
    return section_cls(**kwargs)


def _coerce_like(default: Any, value: Any) -> Any:
    if isinstance(default, bool):
        return bool(value)
    if isinstance(default, int) and not isinstance(value, bool):
        try:
            return int(value)
        except (TypeError, ValueError):
            return default
    if isinstance(default, float):
        try:
            return float(value)
        except (TypeError, ValueError):
            return default
    return value


def _migrate(raw: Dict[str, Any]) -> Dict[str, Any]:
    """旧扁平配置 -> 新分 section；多余键忽略，缺失键回填默认。"""
    if not isinstance(raw, dict):
        raise ConfigError("config.json 顶层必须是对象")
    if isinstance(raw.get('storage'),dict) and 'attendance_demo_mode' in raw['storage']:
        if type(raw['storage']['attendance_demo_mode']) is not bool:
            raise ConfigError('storage.attendance_demo_mode 必须使用 JSON true 或 false')
    sections = {name: dict(raw.get(name) or {}) for name in
                ("serial", "camera", "vision", "gimbal", "llm", "tts", "ui", "storage") if isinstance(raw.get(name), dict)}
    defaults = {
        "serial": SerialConfig(), "camera": CameraConfig(), "vision": VisionConfig(),
        "gimbal": GimbalConfig(), "llm": LlmConfig(), "tts": TtsConfig(),
        "ui": UiConfig(), "storage": StorageConfig(),
    }
    for legacy, (section, key) in LEGACY_KEYS.items():
        if legacy not in raw:
            continue
        target = sections.setdefault(section, {})
        if key in target:
            continue
        target[key] = _coerce_like(getattr(defaults[section], key), raw[legacy])
    for section, values in sections.items():
        section_defaults = defaults[section]
        for key, value in list(values.items()):
            if hasattr(section_defaults, key):
                values[key] = _coerce_like(getattr(section_defaults, key), value)
    result = {}
    for section, section_defaults in defaults.items():
        result[section] = asdict(section_defaults)
        result[section].update(
            {k: v for k, v in sections.get(section, {}).items() if hasattr(section_defaults, k)}
        )
    return result
