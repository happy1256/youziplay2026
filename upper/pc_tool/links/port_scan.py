"""Serial port discovery for the C30D gimbal (CH343 USB CDC-ACM).

Verified on this board: the lower MCU is a 1a86:55d4 CH343 exposed through cdc_acm
as /dev/ttyACM0, with the stable symlink
/dev/serial/by-id/usb-1a86_USB_Single_Serial_5CF0015616-if00.
config.json used to point at /dev/ttyUSB0, which never exists, so the log repeated
"could not open port" forever.

Resolution order (first hit wins):
  1) the configured path, if it exists right now;
  2) a /dev/serial/by-id symlink whose name matches the hint list;
  3) sysfs USB VID:PID / product string match (survives a re-plugged adapter);
  4) the last port that worked (persisted by the caller).
"""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Iterable, List, Optional, Sequence, Tuple

BY_ID_DIR = Path("/dev/serial/by-id")
SYSFS_TTY = Path("/sys/class/tty")
DEV_DIR = Path("/dev")

# Default hints: CH340/CH343 (1a86:55d4 and friends), generic STM32 virtual COM
DEFAULT_HINTS = ("1a86", "ch34", "ttyacm", "ch340", "ch341", "stm32", "usart")


def _hint_list(hints) -> Tuple[str, ...]:
    if not hints:
        return DEFAULT_HINTS
    if isinstance(hints, str):
        items = [item.strip().lower() for item in re.split(r"[,;\s]+", hints) if item.strip()]
    else:
        items = [str(item).strip().lower() for item in hints if str(item).strip()]
    return tuple(items) or DEFAULT_HINTS


def _matches(text: str, hints: Sequence[str]) -> bool:
    lowered = (text or "").lower()
    return any(hint in lowered for hint in hints)


def _by_id_candidates(hints: Sequence[str]) -> List[str]:
    matches: List[str] = []
    try:
        entries = sorted(BY_ID_DIR.iterdir())
    except OSError:
        return matches
    for entry in entries:
        if _matches(entry.name, hints):
            matches.append(str(entry))
    return matches


def _usb_identity(node: Path) -> str:
    """从 /sys/class/tty/ttyACM0/device 往上找 idVendor/idProduct/product 并拼起来。"""
    parts: List[str] = []
    current = node
    for _ in range(4):  # usb 设备目录通常在 2~3 层之上
        if current is None or not current.exists():
            break
        for name in ("idVendor", "idProduct", "product", "manufacturer", "interface"):
            candidate = current / name
            try:
                if candidate.exists():
                    parts.append(candidate.read_text(errors="ignore").strip())
            except OSError:
                continue
        if (current / "idVendor").exists():
            break
        current = current.parent
    return " ".join(part for part in parts if part)


def _tty_candidates(hints: Sequence[str]) -> List[str]:
    matches: List[str] = []
    try:
        entries = sorted(SYSFS_TTY.glob("ttyACM*")) + sorted(SYSFS_TTY.glob("ttyUSB*"))
    except OSError:
        return matches
    for entry in entries:
        device = DEV_DIR / entry.name
        if not device.exists():
            continue
        text = entry.name + " " + _usb_identity(entry / "device")
        if _matches(text, hints):
            matches.append(str(device))
    return matches


def discover_serial_port(
    configured: str = "",
    hints=DEFAULT_HINTS,
    exclude: Iterable[str] = (),
    last_good: Optional[str] = None,
) -> Tuple[str, str]:
    """返回 (端口, 说明)。找不到任何端口时返回配置值，让上层给出准确报错。"""
    patterns = _hint_list(hints)
    blocked = {str(item) for item in exclude if item}
    resolved: List[Tuple[str, str]] = []

    if configured and Path(configured).exists() and configured not in blocked:
        return configured, "配置端口存在"

    if configured and configured not in blocked:
        # 配置的是 by-id 软链但设备换了名字：同目录下再找一个能用的
        resolved.append((configured, "配置端口不存在，按提示词重新扫描"))

    for candidate in _by_id_candidates(patterns):
        if candidate in blocked:
            continue
        resolved.append((candidate, "by-id 匹配 %s" % ",".join(patterns)))
        break

    for candidate in _tty_candidates(patterns):
        if candidate in blocked:
            continue
        resolved.append((candidate, "sysfs USB 识别匹配"))
        break

    if last_good and Path(last_good).exists() and last_good not in blocked:
        resolved.append((last_good, "上次可用端口"))

    for port, reason in resolved:
        if Path(port).exists() and port not in blocked:
            return port, reason
    return configured, "未找到可用串口（按提示词 %s）" % ",".join(patterns)


def list_serial_ports(hints=DEFAULT_HINTS) -> List[dict]:
    """设置页"扫描"按钮用：列出候选端口与来源，便于人工确认。"""
    patterns = _hint_list(hints)
    rows: List[dict] = []
    seen = set()
    for path in _by_id_candidates(patterns):
        try:
            target = str(Path(path).resolve())
        except OSError:
            target = ""
        rows.append({"port": path, "kind": "by-id", "target": target, "detail": Path(path).name})
        seen.add(target)
    for path in _tty_candidates(patterns):
        try:
            if str(Path(path).resolve()) in seen:
                continue
        except OSError:
            pass
        rows.append({
            "port": path,
            "kind": "tty",
            "target": path,
            "detail": _usb_identity(SYSFS_TTY / Path(path).name / "device"),
        })
    return rows


def platform_note() -> str:
    """给设置页的一句说明：解释为什么默认值不是 /dev/ttyUSB0。"""
    if sys.platform.startswith("linux"):
        return "CH343 是 CDC-ACM，设备名是 /dev/ttyACM*（不是 ttyUSB*）"
    return "非 Linux 平台，请手动填写串口名"
