"""语音播报模块链路（AA 55 00 XX FB）。

这是**另一台设备**，独立串口独立线程；不要和 C30D 云台的 8 字节帧混在一个串口上。
语音模块是命令驱动，不需要心跳；收到什么就按 V4 格式切帧上报给界面。
"""
from __future__ import annotations

from typing import Callable, Optional

from core.protocol import v4

from .base import BaseLink, LinkCallbacks, LinkConfig, Transport, default_transport_factory


class VoiceLink(BaseLink):
    def __init__(
        self,
        config: LinkConfig,
        callbacks: Optional[LinkCallbacks] = None,
        transport_factory: Callable[[str, int], Transport] = default_transport_factory,
    ) -> None:
        super().__init__(
            config=config,
            callbacks=callbacks or LinkCallbacks(),
            transport_factory=transport_factory,
        )
        self._buf = bytearray()

    def send_command(self, cmd_id: int) -> bool:
        payload = v4.pack(cmd_id)
        return self._write(payload, code=cmd_id)

    def on_connected(self) -> None:
        self._buf.clear()

    def io_cycle(self) -> None:
        transport = self._transport
        if transport is None:
            return
        data = transport.read(64)
        if not data:
            return
        self._buf.extend(data)
        for cmd_id, raw in v4.parse_frames(self._buf):
            self.stats.rx_frames += 1
            import time

            self.stats.last_rx = time.monotonic()
            self.callbacks.on_frame((cmd_id, raw))

    def poll_interval(self) -> float:
        return 0.01
