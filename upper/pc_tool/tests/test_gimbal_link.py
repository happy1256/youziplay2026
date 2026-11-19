"""GimbalLink：心跳复读、目标更新、回中、状态回传、断线重连。

用 FakeTransport 注入，不需要真实 C30D 或 pyserial，可在 CI 上跑。
"""
import struct
import time
import unittest

from core.protocol import c30d
from links.base import LinkCallbacks, LinkConfig
from links.gimbal_serial import GimbalLink, GimbalParams


class FakeTransport:
    is_open = True

    def __init__(self, name="fake"):
        self.name = name
        self.writes = []
        self._inbox = bytearray()
        self.fail_write = False

    def write(self, data):
        if self.fail_write:
            raise OSError("模拟写失败")
        self.writes.append(bytes(data))
        if data[:2] == bytes((0xC5, 0x10)):
            body = bytes((1, 4, 2, 0x5F, 0x2E, 0xE0))
            self.push(b'\x58' + body + bytes((c30d.checksum(body), 0x5C)))
        body = struct.pack('>BBhhHHBH', 1, 1, 0, 0, 1500, 1500, 0x51, 12000)
        self.push(b'\x55' + body + bytes((c30d.checksum(body), 0xBB)))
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


class Recorder:
    def __init__(self):
        self.states = []
        self.errors = []
        self.frames = []

    def callbacks(self):
        return LinkCallbacks(
            on_state=self.states.append,
            on_error=self.errors.append,
            on_frame=self.frames.append,
        )


def decode(frame):
    pan_raw, tilt_raw, flag = struct.unpack(">hhB", frame[1:6])
    return pan_raw / 100.0, tilt_raw / 100.0, flag


class GimbalLinkTest(unittest.TestCase):
    def build(self, transports=None, heartbeat_hz=50.0, recorder=None, autostart=True):
        transports = transports or [FakeTransport()]
        stream = iter(transports)
        recorder = recorder or Recorder()

        def factory(port, baud):
            try:
                return next(stream)
            except StopIteration:
                return transports[-1]

        link = GimbalLink(
            LinkConfig(port="/dev/fake", baud=115200, reconnect_min=0.01, reconnect_max=0.02),
            params=GimbalParams(heartbeat_hz=heartbeat_hz),
            callbacks=recorder.callbacks(),
            transport_factory=factory,
        )
        if autostart:
            link.start()
            time.sleep(0.05)
        return link, transports, recorder

    def test_heartbeat_repeats_even_without_new_target(self):
        link, transports, _ = self.build(heartbeat_hz=50.0)
        try:
            time.sleep(0.2)
        finally:
            link.stop()
        writes = [f for f in transports[0].writes if len(f) == c30d.FRAME_LEN]
        self.assertGreaterEqual(len(writes), 5, "心跳必须持续复读最后一帧")
        for frame in writes:
            self.assertTrue(c30d.verify_frame(frame))
            self.assertEqual(len(frame), c30d.FRAME_LEN)

    def test_set_pose_is_sent_and_enabled(self):
        link, transports, _ = self.build()
        try:
            link.set_pose(12.34, -5.67, enable=True)
            time.sleep(0.12)
        finally:
            link.stop()
        frames = [decode(frame) for frame in transports[0].writes]
        self.assertIn((12.34, -5.67, c30d.FLAG_ENABLE), frames)

    def test_set_pose_clamps_to_firmware_limits(self):
        link, transports, _ = self.build()
        try:
            link.set_pose(500, -500, enable=True)
            time.sleep(0.12)
        finally:
            link.stop()
        frames = [decode(frame) for frame in transports[0].writes]
        self.assertIn((90.0, -30.0, c30d.FLAG_ENABLE), frames)

    def test_jog_is_relative_to_current_target(self):
        link, _, _ = self.build()
        try:
            link.set_pose(10, 5)
            link.jog(5, -5)
            self.assertEqual((link.pose()["pan"], link.pose()["tilt"]), (15.0, 0.0))
        finally:
            link.stop()

    def test_center_burst_and_stop_hold(self):
        link, transports, _ = self.build()
        link.set_pose(30, 10)
        time.sleep(0.08)
        mark = len(transports[0].writes)
        link.center()
        time.sleep(0.15)
        center_frames = [frame for frame in transports[0].writes[mark:] if frame == c30d.build_center_frame()]
        self.assertGreaterEqual(len(center_frames), 2)
        mark = len(transports[0].writes)
        link.stop()
        self.assertEqual(transports[0].writes[-1], c30d.build_error_frame(0, 0, valid=False))

    def test_uplink_status_updates_state(self):
        link, transports, recorder = self.build()
        body = struct.pack(">BBhhHHBH", 10, 1, 1234, -567, 1637, 1437,
                           c30d.STATUS_LINK | c30d.STATUS_TRACKING, 12000)
        frame = bytes((c30d.STATUS_HEAD,)) + body + bytes((c30d.checksum(body), c30d.FRAME_TAIL))
        transports[0].push(b"\x00\x01" + frame + frame)
        try:
            time.sleep(0.15)
            snapshot = link.snapshot()
        finally:
            link.stop()
        self.assertIsNotNone(link.last_status)
        self.assertTrue(any(isinstance(f, c30d.StatusFrame) and f.pan_deg == 12.34
                            for f in recorder.frames))
        self.assertTrue(snapshot["firmware_link"])
        self.assertGreaterEqual(link.stats.rx_frames, 2)
        self.assertTrue(recorder.frames, "上行帧应回调给界面")

    def test_write_failure_triggers_reconnect(self):
        first, second = FakeTransport("first"), FakeTransport("second")
        link, _, recorder = self.build(transports=[first, second])
        first.fail_write = True
        try:
            time.sleep(0.2)
        finally:
            link.stop()
        self.assertIn("offline", recorder.states)
        self.assertTrue(link.stats.tx_errors >= 1)
        self.assertGreaterEqual(link.stats.reconnects, 1)

    def test_snapshot_reports_health_flag(self):
        link, _, _ = self.build()
        try:
            snapshot = link.snapshot()
        finally:
            link.stop()
        self.assertTrue(snapshot["healthy"])
        self.assertLess(snapshot["tx_age"], 0.3)

    def test_disabled_link_does_not_open_port(self):
        link = GimbalLink(
            LinkConfig(port="/dev/fake", enabled=False),
            transport_factory=lambda port, baud: FakeTransport(),
        )
        link.start()
        time.sleep(0.02)
        self.assertEqual(link.state, "disabled")
        self.assertEqual(link.stats.tx_frames, 0)
        link.stop()


if __name__ == "__main__":
    unittest.main()
