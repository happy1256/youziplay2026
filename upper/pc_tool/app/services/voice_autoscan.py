"""语音模块 USB 串口自动发现与自检。

解决的现象：语音模块插上 USB 后，语音页还是显示"未启用"，
要用户自己猜 /dev/ttyUSB1 是哪个口；而且插错口/没插时只有一行"未启用"。

这里做三件事：
1) 扫描 /dev/ttyUSB* /dev/ttyACM*，用"只读探测"分辨哪些口是语音模块；
2) 语音模块插上就自动连（serial.voice_auto_scan=true）；
3) 连上后自动发一条"设备自检"查询命令，看有没有回帧 = 自检通过。
"""
from __future__ import annotations

import glob
import os
import time
from typing import List, Optional, Tuple

from core.protocol import v4

VOICE_PROBE_CMDS = (0x27,)  # 0x27 设备自检


def list_serial_ports() -> List[str]:
    """列出可用串口（按路径排序，ttyUSB 优先）。"""
    ports = sorted(glob.glob("/dev/ttyUSB*")) + sorted(glob.glob("/dev/ttyACM*"))
    return [port for port in ports if os.path.exists(port)]


def probe_port(port: str, baud: int = 115200, timeout: float = 1.2) -> Tuple[bool, str]:
    """在某个口上发一条查询命令，等回帧。

    返回 (是否像语音模块, 说明)。语音模块回的是 AA 55 ... FB 5 字节帧。
    """
    try:
        import serial  # type: ignore
    except Exception as exc:
        return False, "没有 pyserial：%s" % exc
    try:
        with serial.Serial(port, baud, timeout=0.05) as handle:
            handle.reset_input_buffer()
            for cmd_id in VOICE_PROBE_CMDS:
                handle.write(v4.pack(cmd_id))
            handle.flush()
            deadline = time.monotonic() + timeout
            buffer = bytearray()
            while time.monotonic() < deadline:
                data = handle.read(32)
                if data:
                    buffer.extend(data)
                    for _cmd, _raw in v4.parse_frames(buffer):
                        return True, "收到语音模块回帧"
            return False, "没有收到 AA 55 .. FB 回帧"
    except Exception as exc:
        return False, "打开失败：%s" % exc


def discover_voice_port(
    baud: int = 115200,
    exclude: Optional[List[str]] = None,
    timeout: float = 1.2,
) -> Tuple[Optional[str], str]:
    """扫描串口找语音模块；返回 (端口, 说明)。"""
    skip = set(exclude or [])
    tried = []
    for port in list_serial_ports():
        if port in skip:
            continue
        ok, reason = probe_port(port, baud, timeout)
        tried.append("%s:%s" % (os.path.basename(port), "有回帧" if ok else "无回帧"))
        if ok:
            return port, "在 %s 找到语音模块" % port
    return None, "未找到语音模块（试过 %s）" % (", ".join(tried) if tried else "无串口")
