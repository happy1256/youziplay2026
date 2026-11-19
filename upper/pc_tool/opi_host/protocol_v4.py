"""兼容层：V4 协议实现已迁到 core/protocol/v4.py，这里只转发，避免旧脚本失效。"""
from core.protocol.v4 import (  # noqa: F401
    BY_ID,
    COMMANDS,
    GROUPS,
    name_of,
    pack,
    parse_frames,
    parse_stream,
)

__all__ = ["COMMANDS", "BY_ID", "GROUPS", "pack", "parse_stream", "parse_frames", "name_of"]
