"""C30D firmware v1.4 / protocol v2, USART3 115200 8N1.
Downlink: AA absolute angle (8 bytes), AB visual pixel error (10), C5 command (10).
Uplink: 55 status (16), 56 stats (12), 58 handshake (9), 59 errors (12).
All fields are big endian; XOR covers payload only. ASCII is diagnostic-only.
"""
from __future__ import annotations

import re
import struct
from dataclasses import asdict, dataclass
from typing import List, Optional, Tuple

FRAME_HEAD = 0xAA
FRAME_TAIL = 0xBB
FRAME_LEN = 8

FLAG_ENABLE = 0x01
FLAG_CENTER = 0x02

CMD_FRAME_HEAD = 0xC5
CMD_FRAME_TAIL = 0x5C
CMD_FRAME_LEN = 10

STATUS_HEAD = 0x55
STATS_HEAD = 0x56
HELLO_HEAD = 0x58
ERROR_HEAD = 0x59
OBSERVATION_HEAD = 0x57
ERR_FRAME_HEAD = 0xAB
ERR_FRAME_LEN = 10
VISION_IMG_W = 320.0  # 必须与固件 GIMBAL_VIS_IMG_W 一致
UPLINK_LENGTHS = {STATUS_HEAD: 16, STATS_HEAD: 12, HELLO_HEAD: 9, ERROR_HEAD: 12,
                  OBSERVATION_HEAD: 61}
UPLINK_HEADS = tuple(UPLINK_LENGTHS)

# 固件 gimbal.h 的软限位与单位
PAN_MIN_DEG, PAN_MAX_DEG = -90.0, 90.0
TILT_MIN_DEG, TILT_MAX_DEG = -30.0, 30.0
DISPLAY_NEUTRAL_DEG = 90.0
UNIT_PER_DEG = 100.0

STATUS_LINK = 0x01
STATUS_TRACKING = 0x02
STATUS_AT_LIMIT = 0x04
STATUS_PARAM_DIRTY = 0x08
STATUS_OPENLOOP = 0x10
STATUS_LOWVOLT = 0x20
STATUS_HANDSHAKED = 0x40
STATUS_HOME_HOLD = 0x80

# ---------- 调试/标定帧命令字（与 gimbal.h 命令表逐条对应） ----------
CMD_MANUAL_US = 0x01        # a1=上半轴脉宽us  a2=下半轴脉宽us
CMD_MANUAL_DEG = 0x02       # a1=上半轴角度*100  a2=下半轴角度*100
CMD_CENTER = 0x03           # 无参数
CMD_SWEEP = 0x04            # a1=周期ms(>=500)  a2=幅度us
CMD_TRIM = 0x05             # a1=轴(0/1)  a2=相对中位的偏移us
CMD_PID_ENABLE = 0x06       # a1=轴  a2=1开/0关
CMD_SET_KP = 0x07           # a1=轴  a2=Kp*100
CMD_SET_KI = 0x08           # a1=轴  a2=Ki*100
CMD_SET_KD = 0x09           # a1=轴  a2=Kd*100
CMD_SET_OUT_LIMIT = 0x0A    # a1=轴  a2=限幅us
CMD_SET_DIR = 0x0B          # a1=轴  a2=+1或-1
CMD_FEEDBACK = 0x0C         # a1=上半轴角度*100  a2=下半轴角度*100
CMD_FREEZE = 0x0D           # 无参数
CMD_RESUME = 0x0E           # 无参数
CMD_RESTORE_DEFAULT = 0x0F  # 无参数
CMD_VIS_PID = 0x15
CMD_SEARCH = 0x16
CMD_CALIBRATION_PULSE = 0x17  # v1.20: axis, neutral offset us (+/-20), duration 20..150ms
CMD_MICROSTEP_CONFIG = 0x18   # v1.22: slot(0..3), pulse offset us(0..60), step*0.01deg

AXIS_UP, AXIS_DOWN = 0, 1

# 固件工作模式（gimbal.h GIMBAL_MODE_*）
MODE_STOP, MODE_TRACK, MODE_MANUAL, MODE_SWEEP, MODE_SEARCH = 0, 1, 2, 3, 4
MODE_NAMES = {MODE_STOP: "冻结", MODE_TRACK: "跟踪", MODE_MANUAL: "手动", MODE_SWEEP: "扫幅",MODE_SEARCH:'扫描'}

# ---------- 握手（能力位） ----------
# C5 cmd=10 请求，58 二进制9字节回包确认协议版本和能力；无回包视为未确认。
CMD_HELLO = 0x10

CAP_STATUS_FRAME = 0x01   # 会发 0x55 二进制状态帧
CAP_STATS_FRAME = 0x02    # 会发 0x56 统计帧
CAP_TRAJ_PARAM = 0x04
CAP_DEADZONE = 0x08
CAP_SKIP_SELFTEST = 0x10
CAP_ERRF_FRAME = 0x40
CAP_OBSERVATION = 0x80
CAP_ASCII_DEBUG = 0x100   # 仅用于标注兼容文本，非固件能力位

CAPABILITY_NAMES = (
    (CAP_STATUS_FRAME, "状态帧"),
    (CAP_STATS_FRAME, "统计帧"),
    (CAP_TRAJ_PARAM, "轨迹参数"),
    (CAP_DEADZONE, "角度死区"),
    (CAP_SKIP_SELFTEST, "跳过自检"),
    (CAP_ERRF_FRAME, "视觉像素误差"),
    (CAP_OBSERVATION, "双轴PWM观测"),
    (CAP_ASCII_DEBUG, "兼容ASCII"),
)

HELLO_LINE_RE = re.compile(
    r"HB\s+([A-Za-z0-9_.-]+)\s+v?(\d+\.\d+(?:\.\d+)?)"
    r"(?:\s+caps=0x([0-9A-Fa-f]{1,4}))?(?:\s+proto=([A-Za-z0-9_.]+))?"
)


def parse_firmware_version(version) -> Optional[Tuple[int,int,int]]:
    """Parse numeric firmware versions without floating-point comparisons.

    Unknown or malformed versions do not grant motion capabilities. The wire
    normally publishes ``1.23``; optional v-prefixes and patch versions also
    occur in diagnostic handshakes.
    """
    if not isinstance(version,str) or len(version)>64:return None
    match=re.fullmatch(r'[vV]?([0-9]+)\.([0-9]+)(?:\.([0-9]+))?',version.strip())
    if match is None:return None
    try:return tuple(int(part or 0) for part in match.groups())
    except ValueError:return None


def firmware_at_least(version,major: int,minor: int,patch: int=0) -> bool:
    parsed=parse_firmware_version(version)
    return parsed is not None and parsed>=(major,minor,patch)


def is_microstep_firmware(version) -> bool:
    """All firmware from 1.22 onward uses frame-gated continuous-servo control."""
    return firmware_at_least(version,1,22)


def supports_position_firmware(version) -> bool:
    parsed=parse_firmware_version(version)
    return parsed is not None and (1,0,0)<=parsed<(1,22,0)


def supports_search_firmware(version) -> bool:
    parsed=parse_firmware_version(version)
    return parsed is not None and (1,12,0)<=parsed<(1,22,0)


@dataclass(frozen=True)
class HelloInfo:
    """握手回包：固件名 + 版本 + 能力位 + 协议名。"""

    firmware: str
    version: str
    capabilities: int
    protocol: str = ""
    battery_mv: int = 0
    raw: bytes = b""

    @property
    def capability_names(self) -> List[str]:
        return capability_names(self.capabilities)


def capability_names(bits: int) -> List[str]:
    """把能力位翻译成人能读的名字（未知位统一显示成 bit 序号）。"""
    value = int(bits) & 0xFFFFFFFF
    names = [name for mask, name in CAPABILITY_NAMES if value & mask]
    known = 0
    for mask, _ in CAPABILITY_NAMES:
        known |= mask
    for index in range(32):
        bit = 1 << index
        if value & bit and not known & bit:
            names.append("bit%d" % index)
    return names


def parse_hello_line(line: str) -> Optional[HelloInfo]:
    """解析握手回包行；不匹配返回 None（调用方按噪声处理，绝不抛）。"""
    match = HELLO_LINE_RE.search(line or "")
    if not match:
        return None
    firmware, version, caps, protocol = match.groups()
    try:
        bits = int(caps, 16) if caps else 0
    except ValueError:
        bits = 0
    return HelloInfo(firmware=firmware, version=version, capabilities=bits, protocol=protocol or "")


def build_hello_frame() -> bytes:
    """握手探测帧（10 字节调试帧，命令字 0x10，无参数）。"""
    return build_cmd_frame(CMD_HELLO)



def clamp_angles(
    pan: float,
    tilt: float,
    pan_range: Tuple[float, float] = (PAN_MIN_DEG, PAN_MAX_DEG),
    tilt_range: Tuple[float, float] = (TILT_MIN_DEG, TILT_MAX_DEG),
) -> Tuple[float, float]:
    """按固件软限位夹紧；上位机先夹一次，避免把明显越界值发下去又被静默修改。"""
    return (_clamp(pan, pan_range), _clamp(tilt, tilt_range))


def _clamp(value: float, limits: Tuple[float, float]) -> float:
    low, high = limits
    if value != value:  # NaN
        return 0.0
    return low if value < low else high if value > high else float(value)


def _to_raw(deg: float) -> int:
    raw = int(round(float(deg) * UNIT_PER_DEG))
    return 32767 if raw > 32767 else -32768 if raw < -32768 else raw


def checksum(body: bytes) -> int:
    result = 0
    for byte in body:
        result ^= byte
    return result


def build_frame(pan_deg: float, tilt_deg: float, enable: bool = True, center: bool = False) -> bytes:
    """构造下行 8 字节帧。center=True 时 bit1 置位，固件优先执行回中。"""
    flag = (FLAG_ENABLE if enable else 0) | (FLAG_CENTER if center else 0)
    body = struct.pack(">hhB", _to_raw(pan_deg), _to_raw(tilt_deg), flag & 0xFF)
    return bytes((FRAME_HEAD,)) + body + bytes((checksum(body), FRAME_TAIL))


def build_center_frame() -> bytes:
    return build_frame(0.0, 0.0, enable=False, center=True)


def build_error_frame(err_x: float, err_y: float, valid: bool = True,
                      confidence: int = 100, center: bool = False) -> bytes:
    """10 字节 AB 帧。误差以 320 宽画面为基准；X 向右正，Y 向上正。"""
    flag = (FLAG_ENABLE if valid else 0) | (FLAG_CENTER if center else 0)
    body = struct.pack(">hhBBB", _sat16(round(err_x)), _sat16(round(err_y)),
                       flag, max(0, min(100, int(confidence))), 0)
    return bytes((ERR_FRAME_HEAD,)) + body + bytes((checksum(body), FRAME_TAIL))


def build_hold_frame(pan_deg: float, tilt_deg: float) -> bytes:
    """保持角度但仍占用链路：不带使能位，固件只刷新心跳、不动目标。"""
    return build_frame(pan_deg, tilt_deg, enable=False, center=False)


def verify_frame(frame: bytes) -> bool:
    if len(frame) != FRAME_LEN or frame[-1] != FRAME_TAIL:
        return False
    return checksum(frame[1:6]) == frame[6]


# ---------- 调试/标定帧（0xC5 开头，10 字节） ----------

def build_cmd_frame(cmd: int, a1: int = 0, a2: int = 0, a3: int = 0) -> bytes:
    """构造 10 字节调试帧。a1/a2/a3 按固件定义一律 int16 大端。"""
    body = struct.pack(">Bhhh", cmd & 0xFF, _sat16(a1), _sat16(a2), _sat16(a3))
    return bytes((CMD_FRAME_HEAD,)) + body + bytes((checksum(body), CMD_FRAME_TAIL))


def verify_cmd_frame(frame: bytes) -> bool:
    if len(frame) != CMD_FRAME_LEN or frame[-1] != CMD_FRAME_TAIL:
        return False
    return checksum(frame[1:CMD_FRAME_LEN - 2]) == frame[CMD_FRAME_LEN - 2]


def _sat16(value: int) -> int:
    raw = int(value)
    return 32767 if raw > 32767 else -32768 if raw < -32768 else raw


def build_pid_frame(cmd: int, axis: int, value: float) -> bytes:
    """PID 类命令：Kp/Ki/Kd 下发时固件按 *0.01 还原，所以这里先 *100。"""
    if cmd not in (CMD_SET_KP, CMD_SET_KI, CMD_SET_KD):
        raise ValueError("build_pid_frame 只接受 Kp/Ki/Kd 命令")
    return build_cmd_frame(cmd, axis, int(round(float(value) * 100.0)))


def build_trim_frame(axis: int, offset_us: int) -> bytes:
    return build_cmd_frame(CMD_TRIM, axis, offset_us)


def build_dir_frame(axis: int, direction: int) -> bytes:
    return build_cmd_frame(CMD_SET_DIR, axis, 1 if direction >= 0 else -1)


def build_out_limit_frame(axis: int, limit_us: int) -> bytes:
    return build_cmd_frame(CMD_SET_OUT_LIMIT, axis, limit_us)


def build_manual_us_frame(up_us: int, down_us: int) -> bytes:
    return build_cmd_frame(CMD_MANUAL_US, up_us, down_us)


def build_sweep_frame(period_ms: int, amplitude_us: int) -> bytes:
    return build_cmd_frame(CMD_SWEEP, max(500, int(period_ms)), amplitude_us)


def build_microstep_config_frame(slot: int, pulse_us: int, step_deg: float) -> bytes:
    """Configure one v1.22 frame-gated microstep direction.

    Slots are pan+, pan-, tilt+, tilt-.  A zero pulse explicitly disables the
    slot; otherwise the estimated step must be 0.01..2.00 degrees.
    """
    if slot not in (0, 1, 2, 3):
        raise ValueError("微步方向槽必须是0..3")
    pulse = int(pulse_us)
    if pulse != pulse_us or not 0 <= pulse <= 60:
        raise ValueError("微步PWM偏移必须是0..60us整数")
    step_cdeg = int(round(float(step_deg) * 100.0))
    if pulse == 0:
        step_cdeg = 0
    elif not 1 <= step_cdeg <= 200:
        raise ValueError("微步估计角度必须是0.01..2.00度")
    return build_cmd_frame(CMD_MICROSTEP_CONFIG, slot, pulse, step_cdeg)


@dataclass(frozen=True)
class DebugFrame:
    mode: int
    low_voltage: int
    battery_mv: int
    up_target_deg: float
    up_actual_deg: float
    down_target_deg: float
    down_actual_deg: float
    raw: str = ""

    @property
    def mode_name(self) -> str:
        return MODE_NAMES.get(self.mode, "未知%d" % self.mode)

    @property
    def battery_v(self) -> float:
        return self.battery_mv / 1000.0


# "M1 L0 V12.06 | U t123 a100 | D t-50 a-50"
# t/a 是固件用 *10 打印的整数，直接 /10 还原成度，避免浮点 printf。
DEBUG_LINE_RE = re.compile(
    r"M(-?\d+)\s+L(-?\d+)\s+V(-?\d+)\.(\d+)"
    r"(?:\s*\|\s*U\s+t(-?\d+)\s+a(-?\d+)\s*\|\s*D\s+t(-?\d+)\s+a(-?\d+))?"
)


def parse_debug_line(line: str) -> Optional[DebugFrame]:
    """解析固件 2Hz 的 ASCII 调试行；不匹配返回 None（噪声/半行都由调用方缓冲）。"""
    match = DEBUG_LINE_RE.search(line)
    if not match:
        return None
    groups = match.groups()
    whole, frac = int(groups[2]), groups[3]

    def _deg(index: int) -> float:
        return int(groups[index]) / 10.0 if groups[index] is not None else 0.0

    return DebugFrame(
        mode=int(groups[0]),
        low_voltage=int(groups[1]),
        battery_mv=whole * 1000 + int(frac.ljust(2, "0")[:2]) * 10,
        up_target_deg=_deg(4),
        up_actual_deg=_deg(5),
        down_target_deg=_deg(6),
        down_actual_deg=_deg(7),
        raw=match.group(0),
    )


class DebugLineAssembler:
    """把逐块收到的字节流按行切开，只交出能解析成 DebugFrame 的完整行。

    C30D 固件当前**不发送** 0x55/0x56 二进制状态帧，上行只有 printf 文本；
    界面上"固件在线"的判定必须建立在这条 ASCII 行上。
    """

    MAX_LINE = 256

    def __init__(self) -> None:
        self._buf = bytearray()
        self.lines = 0
        self.bad_lines = 0

    def feed(self, data: bytes) -> List[DebugFrame]:
        if not data:
            return []
        self._buf.extend(data)
        out: List[DebugFrame] = []
        while True:
            index = self._buf.find(b"\n")
            if index < 0:
                break
            raw = bytes(self._buf[:index])
            del self._buf[: index + 1]
            text = raw.decode("ascii", "ignore").strip("\r\0 ")
            if not text:
                continue
            self.lines += 1
            frame = parse_debug_line(text)
            if frame is None:
                self.bad_lines += 1
            else:
                out.append(frame)
        if len(self._buf) > self.MAX_LINE:  # 防御：一直没有换行说明不是调试行
            self.bad_lines += 1
            self._buf.clear()
        return out

    def reset(self) -> None:
        self._buf.clear()



class UplinkAssembler:
    """按帧头对应的固定长度解包；帧内换行和帧头均属于合法载荷。"""

    MAX_LINE = 512

    def __init__(self) -> None:
        self._buf = bytearray()
        self.debug_lines = self.bad_lines = self.status_frames = 0
        self.stats_frames = self.hello_lines = self.checksum_errors = 0

    def feed(self, data: bytes) -> List[object]:
        self._buf.extend(data)
        events = []
        while self._buf:
            head = self._buf[0]
            length = UPLINK_LENGTHS.get(head)
            if length is not None:
                if len(self._buf) < length:
                    break
                frame = bytes(self._buf[:length])
                if verify_uplink(frame):
                    del self._buf[:length]
                    event = self._decode_binary(frame)
                    if event is not None:
                        events.append(event)
                    continue
                self.checksum_errors += 1
                del self._buf[0]
                continue
            # Text is optional. Never split a binary frame at a payload LF.
            newline = self._buf.find(b"\n")
            binary = next((i for i, b in enumerate(self._buf) if b in UPLINK_HEADS), None)
            # ASCII contains 'U' (55) and 'V' (56). A complete debug/hello
            # line is accepted only when its leading bytes are textual.
            if newline >= 0 and self._buf[0] in (ord("M"), ord("H")):
                raw = bytes(self._buf[:newline])
                event = parse_hello_line(raw.decode("ascii", "ignore")) or parse_debug_line(
                    raw.decode("ascii", "ignore"))
                if event is not None:
                    del self._buf[:newline + 1]
                    self.debug_lines += 1
                    if isinstance(event, HelloInfo):
                        self.hello_lines += 1
                    events.append(event)
                    continue
            if newline < 0 and self._buf[0] in (ord("M"), ord("H")) and len(self._buf) < self.MAX_LINE:
                break
            if binary is not None:
                del self._buf[:binary]
                continue
            if newline >= 0:
                del self._buf[:newline + 1]
                self.bad_lines += 1
                continue
            if len(self._buf) > self.MAX_LINE:
                self._buf.clear()
                self.bad_lines += 1
            break
        return events

    def _decode_binary(self, frame: bytes) -> object:
        head = frame[0]
        if head == HELLO_HEAD:
            self.hello_lines += 1
            return HelloInfo("C30D", "%d.%d" % (frame[1], frame[2]), frame[4],
                             str(frame[3]), int.from_bytes(frame[5:7], "big"), frame)
        if head == STATUS_HEAD:
            self.status_frames += 1
            seq, mode, pan, tilt, pan_us, tilt_us, status, mv = struct.unpack(">BBhhHHBH", frame[1:-2])
            return StatusFrame(pan / 100.0, tilt / 100.0, status, frame,
                               seq, mode, pan_us, tilt_us, mv)
        if head == STATS_HEAD:
            self.stats_frames += 1
            uptime, rx, errors, status = struct.unpack(">IHHB", frame[1:-2])
            return StatsFrame(rx, errors, status, frame, uptime)
        if head == OBSERVATION_HEAD:
            if frame[1] != 1:
                return None  # Future schemas cannot masquerade as schema1 data.
            schema, seq, flags, confidence, age = struct.unpack_from('>BBBBH', frame, 1)
            axes = []
            for offset in (7, 29):
                cmd, planned, estimate, pwm, speed, error, kp, ki, kd, low, high = struct.unpack_from(
                    '>hhhHhhHHHhh', frame, offset)
                axes.append(ServoAxisObservation(cmd/100., planned/100., estimate/100., pwm,
                            speed/10., error, kp/100., ki/100., kd/100., low/100., high/100.))
            battery, received, errors, mode, status = struct.unpack_from('>HHHBB', frame, 51)
            return ServoObservation(schema, seq, flags, confidence,
                                    None if age == 65535 else age, tuple(axes),
                                    battery, received, errors, mode, status, frame)
        mask, a, b, c, d = struct.unpack(">BHHHH", frame[1:-2])
        return ErrorFrame(mask, a, b, c, d, frame)

    def reset(self) -> None:
        self._buf.clear()


def verify_uplink(frame: bytes) -> bool:
    if not frame or len(frame) != UPLINK_LENGTHS.get(frame[0]):
        return False
    tail = CMD_FRAME_TAIL if frame[0] == HELLO_HEAD else FRAME_TAIL
    return frame[-1] == tail and checksum(frame[1:-2]) == frame[-2]


@dataclass(frozen=True)
class ServoAxisObservation:
    target_deg: float
    planned_deg: float
    estimated_deg: float
    pwm_us: int
    planned_speed_dps: float
    error_px: int
    kp: float
    ki: float
    kd: float
    min_deg: float
    max_deg: float


@dataclass(frozen=True)
class ServoObservation:
    schema: int
    seq: int
    flags: int
    confidence: int
    visual_age_ms: Optional[int]
    axes: tuple
    battery_mv: int
    rx_frames: int
    rx_errors: int
    mode: int
    status: int
    raw: bytes = b''

    def as_dict(self) -> dict:
        return {'schema': self.schema, 'seq': self.seq, 'flags': self.flags,
                'confidence': self.confidence, 'visual_age_ms': self.visual_age_ms,
                'visual_valid': bool(self.flags & 1),
                'home_active': bool(self.flags & 0x40),
                'search_active': bool(self.flags & 0x80),
                'axes': [dict(asdict(axis), at_limit=bool(self.flags & (0x10 << i)),
                              measured_deg=None, current_ma=None, temperature_c=None,
                              servo_connected=None) for i, axis in enumerate(self.axes)],
                'battery_mv': self.battery_mv, 'rx_frames': self.rx_frames,
                'rx_errors': self.rx_errors, 'mode': self.mode, 'status': self.status,
                'feedback_kind': 'pwm_estimate'}


@dataclass(frozen=True)
class StatusFrame:
    pan_deg: float
    tilt_deg: float
    status: int
    raw: bytes = b""
    seq: int = 0
    mode: int = 0
    pan_us: int = 0
    tilt_us: int = 0
    battery_mv: int = 0

    @property
    def link_online(self) -> bool:
        return bool(self.status & STATUS_LINK)

    @property
    def tracking(self) -> bool:
        return bool(self.status & STATUS_TRACKING)

    @property
    def at_limit(self) -> bool:
        return bool(self.status & STATUS_AT_LIMIT)

    @property
    def open_loop(self) -> bool:
        return bool(self.status & STATUS_OPENLOOP)

    @property
    def home_active(self) -> bool:
        return bool(self.status & STATUS_HOME_HOLD)

    @property
    def battery_v(self) -> float:
        return self.battery_mv / 1000.0

    @property
    def param_dirty(self) -> bool:
        return False  # bit3 is SELFTEST in this firmware, not parameter-dirty.


@dataclass(frozen=True)
class StatsFrame:
    rx_frames: int
    rx_errors: int
    status: int
    raw: bytes = b""
    uptime: int = 0


@dataclass(frozen=True)
class ErrorFrame:
    mask: int
    head_errors: int
    xor_errors: int
    length_errors: int
    uart_errors: int
    raw: bytes = b""


def _drain(buf: bytearray) -> List[Tuple[int, bytes]]:
    out = []
    while buf:
        head = buf[0]
        length = UPLINK_LENGTHS.get(head)
        if length is None:
            del buf[0]
            continue
        if len(buf) < length:
            break
        frame = bytes(buf[:length])
        if verify_uplink(frame):
            out.append((head, frame))
            del buf[:length]
        else:
            del buf[0]
    return out


def parse_status(buf: bytearray) -> List[StatusFrame]:
    parser = UplinkAssembler()
    return [parser._decode_binary(frame) for head, frame in _drain(buf) if head == STATUS_HEAD]


def parse_stats(buf: bytearray) -> List[StatsFrame]:
    parser = UplinkAssembler()
    return [parser._decode_binary(frame) for head, frame in _drain(buf) if head == STATS_HEAD]


class FrameAssembler:
    """Binary-only raw frame adapter for diagnostics."""

    def __init__(self) -> None:
        self._buf = bytearray()
        self.noise_bytes = self.checksum_errors = self.frames = 0

    def feed(self, data: bytes) -> List[Tuple[int, bytes]]:
        self._buf.extend(data)
        out = []
        while self._buf:
            length = UPLINK_LENGTHS.get(self._buf[0])
            if length is None:
                del self._buf[0]
                self.noise_bytes += 1
                continue
            if len(self._buf) < length:
                break
            frame = bytes(self._buf[:length])
            if verify_uplink(frame):
                out.append((frame[0], frame))
                self.frames += 1
                del self._buf[:length]
            else:
                self.checksum_errors += 1
                del self._buf[0]
        return out

    def reset(self) -> None:
        self._buf.clear()
