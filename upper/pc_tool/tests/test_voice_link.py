"""VoiceLink：V4 帧发送、接收切帧、粘包、队列化。
不需要真实串口与 pyserial（用 FakeTransport 注入）。
"""
import time
import unittest

from core.protocol import v4
from links.base import LinkCallbacks, LinkConfig
from links.voice_v4 import VoiceLink


class FakeTransport:
    is_open = True

    def __init__(self):
        self.writes = []
        self._inbox = bytearray()

    def write(self, data):
        self.writes.append(bytes(data))
        return len(data)

    def read(self, size):
        if not self._inbox:
            time.sleep(0.001)
            return b""
        chunk = bytes(self._inbox[:size])
        del self._inbox[:size]
        return chunk

    def close(self):
        self.is_open = False

    def push(self, data):
        self._inbox.extend(data)


class VoiceLinkTest(unittest.TestCase):
    def build(self):
        transport = FakeTransport()
        received = []
        link = VoiceLink(
            LinkConfig(port="/dev/fake-voice", reconnect_min=0.01, reconnect_max=0.02),
            callbacks=LinkCallbacks(on_frame=received.append),
            transport_factory=lambda port, baud: transport,
        )
        link.start()
        time.sleep(0.05)
        return link, transport, received

    def test_send_command_writes_v4_frame(self):
        link, transport, _ = self.build()
        try:
            self.assertTrue(link.send_command(0x01))
            time.sleep(0.02)
        finally:
            link.stop()
        self.assertIn(bytes((0xAA, 0x55, 0x00, 0x01, 0xFB)), transport.writes)
        self.assertGreaterEqual(link.stats.tx_frames, 1)

    def test_receive_sticky_frames(self):
        link, transport, received = self.build()
        transport.push(v4.pack(0x0E) + v4.pack(0x12))
        try:
            time.sleep(0.12)
        finally:
            link.stop()
        ids = [cid for cid, _ in received]
        self.assertEqual(ids, [0x0E, 0x12])

    def test_receive_half_frame(self):
        link, transport, received = self.build()
        frame = v4.pack(0x2C)
        transport.push(frame[:3])
        time.sleep(0.06)
        transport.push(frame[3:])
        try:
            time.sleep(0.12)
        finally:
            link.stop()
        self.assertEqual([cid for cid, _ in received], [0x2C])

    def test_shared_port_with_gimbal_is_rejected_by_config(self):
        from core.config import Config, ConfigError

        with self.assertRaises(ConfigError):
            Config.from_dict(
                {
                    "serial": {
                        "gimbal_port": "/dev/ttyUSB0",
                        "voice_port": "/dev/ttyUSB0",
                        "voice_enabled": True,
                        "gimbal_enabled": True,
                    }
                }
            )


if __name__ == "__main__":
    unittest.main()
