"""串口自动探测、握手能力位、侧脸双跑坐标映射、检测耗时统计。

这些用例全部用临时目录/替身，不依赖真实 CH343 硬件，可在 CI 上跑。
"""
import os
import struct
import tempfile
import time
import unittest
from pathlib import Path

import numpy as np

from core.protocol import c30d
from links import port_scan
from links.base import LinkCallbacks, LinkConfig
from links.gimbal_serial import GimbalLink, GimbalParams

try:
    import cv2
except Exception:  # pragma: no cover
    cv2 = None


# ---------------------------------------------------------------- 串口探测

class PortScanTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.by_id = self.root / "by-id"
        self.sysfs = self.root / "sys"
        self.dev = self.root / "dev"
        for folder in (self.by_id, self.sysfs, self.dev):
            folder.mkdir(parents=True, exist_ok=True)
        self._saved = (port_scan.BY_ID_DIR, port_scan.SYSFS_TTY, port_scan.DEV_DIR)
        port_scan.BY_ID_DIR = self.by_id
        port_scan.SYSFS_TTY = self.sysfs
        port_scan.DEV_DIR = self.dev

    def tearDown(self):
        port_scan.BY_ID_DIR, port_scan.SYSFS_TTY, port_scan.DEV_DIR = self._saved
        self.tmp.cleanup()

    def make_tty(self, name, vendor="1a86", product="55d4", product_name="USB Single Serial"):
        tty_dir = self.sysfs / name / "device"
        tty_dir.mkdir(parents=True, exist_ok=True)
        (tty_dir / "idVendor").write_text(vendor)
        (tty_dir / "idProduct").write_text(product)
        (tty_dir / "product").write_text(product_name)
        device = self.dev / name
        device.write_text("")
        return device

    def make_by_id(self, link_name, target):
        link = self.by_id / link_name
        link.symlink_to(target)
        return link

    def test_configured_port_wins_when_it_exists(self):
        device = self.make_tty("ttyACM0")
        port, reason = port_scan.discover_serial_port(str(device))
        self.assertEqual(port, str(device))
        self.assertIn("存在", reason)

    def test_by_id_match_used_when_configured_is_stale(self):
        """配置写了不存在的 /dev/ttyUSB0，要能自动切到 by-id 的 CH343。"""
        device = self.make_tty("ttyACM0")
        link = self.make_by_id("usb-1a86_USB_Single_Serial_5CF0015616-if00", device)
        port, reason = port_scan.discover_serial_port(
            str(self.dev / "ttyUSB0"), hints="1a86,CH34,ttyACM"
        )
        self.assertEqual(port, str(link))
        self.assertIn("by-id", reason)

    def test_sysfs_identity_match_without_by_id(self):
        device = self.make_tty("ttyACM7", vendor="1a86", product="55d4")
        port, reason = port_scan.discover_serial_port(str(self.dev / "missing"), hints="1a86")
        self.assertEqual(port, str(device))
        self.assertIn("sysfs", reason)

    def test_unknown_device_is_not_claimed(self):
        """不是 CH34x / STM32 的串口不能乱认领，否则会把云台接到别的设备上。"""
        self.make_tty("ttyACM1", vendor="0403", product="6001", product_name="FT232R")
        port, reason = port_scan.discover_serial_port(str(self.dev / "missing"), hints="1a86,ch34")
        self.assertNotIn("ttyACM1", port)
        self.assertIn("未找到", reason)

    def test_exclude_prevents_voice_port_collision(self):
        device = self.make_tty("ttyACM0")
        port, _ = port_scan.discover_serial_port(
            str(self.dev / "missing"), hints="1a86,ttyACM", exclude=[str(device)]
        )
        self.assertNotEqual(port, str(device))

    def test_last_good_port_is_last_resort(self):
        device = self.make_tty("ttyACM5", vendor="1234", product="5678", product_name="Other")
        port, reason = port_scan.discover_serial_port(
            str(self.dev / "missing"), hints="nosuchvendor", last_good=str(device)
        )
        self.assertEqual(port, str(device))
        self.assertIn("上次可用", reason)

    def test_hint_string_is_split_on_commas_and_spaces(self):
        patterns = port_scan._hint_list("1a86, CH34 ;ttyACM  STM32")
        for expected in ("1a86", "ch34", "ttyacm", "stm32"):
            self.assertIn(expected, patterns)

    def test_list_serial_ports_reports_kind_and_detail(self):
        device = self.make_tty("ttyACM0")
        self.make_by_id("usb-1a86_USB_Single_Serial_5CF0015616-if00", device)
        rows = port_scan.list_serial_ports("1a86,ttyACM")
        kinds = {row["kind"] for row in rows}
        self.assertIn("by-id", kinds)
        self.assertTrue(all(row["port"] for row in rows))


# ---------------------------------------------------------------- 握手能力位

class CapabilityBitsTest(unittest.TestCase):
    def test_parse_hello_line(self):
        info = c30d.parse_hello_line("HB C30D v1.2.3 caps=0x07 proto=v4")
        self.assertIsNotNone(info)
        self.assertEqual(info.firmware, "C30D")
        self.assertEqual(info.version, "1.2.3")
        self.assertEqual(info.capabilities, 0x07)
        self.assertEqual(info.protocol, "v4")

    def test_parse_hello_without_caps(self):
        info = c30d.parse_hello_line("HB tiny v0.1")
        self.assertIsNotNone(info)
        self.assertEqual(info.capabilities, 0x00)
        self.assertEqual(info.capability_names, [])

    def test_capability_names_cover_all_known_bits(self):
        names = c30d.capability_names(0x5F)
        for expected in ("状态帧", "统计帧", "轨迹参数", "角度死区", "跳过自检", "视觉像素误差"):
            self.assertIn(expected, names)

    def test_unknown_bits_are_reported_as_bit_index(self):
        names = c30d.capability_names(1 << 20)
        self.assertEqual(names, ["bit20"])

    def test_hello_frame_is_valid_10_bytes(self):
        frame = c30d.build_hello_frame()
        self.assertEqual(len(frame), c30d.CMD_FRAME_LEN)
        self.assertEqual(frame[0], c30d.CMD_FRAME_HEAD)
        self.assertEqual(frame[1], c30d.CMD_HELLO)
        self.assertEqual(frame[-1], c30d.CMD_FRAME_TAIL)
        self.assertTrue(c30d.verify_cmd_frame(frame))
        # 下行字节不许改：握手帧必须是 c5 10 00 00 00 00 00 00 10 5c
        self.assertEqual(frame.hex(), "c510000000000000105c")

    def test_assembler_recognises_hello_line(self):
        assembler = c30d.UplinkAssembler()
        events = assembler.feed(b"HB C30D v1.2 caps=0x05 proto=v4\r\n")
        self.assertEqual(len(events), 1)
        self.assertIsInstance(events[0], c30d.HelloInfo)
        self.assertEqual(assembler.hello_lines, 1)

    def test_assembler_separates_hello_and_debug_lines(self):
        assembler = c30d.UplinkAssembler()
        data = b"HB C30D v1.2 caps=0x04\r\nM1 L0 V12.06 | U t123 a100 | D t-50 a-50\r\n"
        events = assembler.feed(data)
        kinds = [type(event).__name__ for event in events]
        self.assertEqual(kinds, ["HelloInfo", "DebugFrame"])


class FakeTransport:
    is_open = True

    def __init__(self, name="fake"):
        self.name = name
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


class HandshakeLifecycleTest(unittest.TestCase):
    def build(self, transport, **params):
        errors = []
        link = GimbalLink(
            LinkConfig(port="/dev/fake", baud=115200, reconnect_min=0.01, reconnect_max=0.02),
            params=GimbalParams(heartbeat_hz=50.0, handshake_timeout=0.3,
                                handshake_retries=1, auto_scan=False, **params),
            callbacks=LinkCallbacks(on_error=errors.append),
            transport_factory=lambda port, baud: transport,
        )
        return link, errors

    def test_hello_frame_is_sent_on_connect(self):
        transport = FakeTransport()
        link, _ = self.build(transport)
        link.start()
        try:
            time.sleep(0.1)
        finally:
            link.stop()
        self.assertTrue(any(frame[:2] == bytes((c30d.CMD_FRAME_HEAD, c30d.CMD_HELLO))
                            for frame in transport.writes))

    def test_silent_firmware_is_not_treated_as_link_failure(self):
        """0x10 无回包是现状固件的正常表现：不许判成链路故障。"""
        transport = FakeTransport()
        link, errors = self.build(transport)
        link.start()
        try:
            time.sleep(0.6)
            state = link.handshake_state
        finally:
            link.stop()
        self.assertEqual(state, "timeout")
        self.assertTrue(any("0x10" in message or "握手" in message for message in errors))
        self.assertEqual(link.capabilities, 0)
        self.assertFalse(link.snapshot()['healthy'])

    def test_hello_reply_sets_capabilities(self):
        transport = FakeTransport()
        link, _ = self.build(transport)
        link.start()
        try:
            body = bytes((1, 4, 2, 0x5F, 0x2E, 0xE0))
            transport.push(b'\x58' + body + bytes((c30d.checksum(body), 0x5C)))
            time.sleep(0.2)
            state = link.handshake_state
            caps = link.capabilities
        finally:
            link.stop()
        self.assertEqual(state, "ok")
        self.assertEqual(caps, 0x5F)
        self.assertEqual(link.firmware_version, "1.4")

    def test_ascii_debug_line_marks_handshake_alive(self):
        transport = FakeTransport()
        link, _ = self.build(transport)
        link.start()
        try:
            transport.push(b"M1 L0 V12.06 | U t123 a100 | D t-50 a-50\r\n")
            time.sleep(0.2)
            self.assertEqual(link.handshake_state, "sent")
            self.assertFalse(link.ready())
        finally:
            link.stop()

    def test_binary_status_frame_counts_as_online(self):
        transport = FakeTransport()
        link, _ = self.build(transport)
        body = struct.pack(">BBhhHHBH", 10, 1, 0, 0, 1500, 1500, c30d.STATUS_LINK, 12000)
        frame = bytes((c30d.STATUS_HEAD,)) + body + bytes((c30d.checksum(body), c30d.FRAME_TAIL))
        link.start()
        try:
            transport.push(frame)
            time.sleep(0.2)
            state = link.handshake_state
        finally:
            link.stop()
        self.assertEqual(state, "sent")

    def test_probe_reports_raw_bytes(self):
        transport = FakeTransport()
        link, _ = self.build(transport)
        link.start()
        try:
            transport.push(b"\x00\xff hello")
            time.sleep(0.15)
            info = link.probe()
        finally:
            link.stop()
        self.assertIn("hello", info["raw_text"])
        self.assertGreater(info["raw_len"], 0)


# ---------------------------------------------------------------- 侧脸双跑坐标

@unittest.skipIf(cv2 is None, "needs OpenCV")
class ProfileMappingTest(unittest.TestCase):
    def test_flipped_box_maps_back_to_original_side(self):
        """镜像检测得到的框，必须能映射回原图对应一侧（否则右脸整体偏移）。"""
        from opi_host.vision import MultiDetector

        detector = MultiDetector(320, 1.5, profile_scan=True, profile_min_face_size=8,
                                 profile_width=320, confirm_frames=1)
        # 假级联：只在"镜像后"的左侧报一个框
        class StubCascade:
            def __init__(self, box):
                self.box = box

            def detectMultiScale(self, work, scale, neighbors, minSize=None):
                if work.shape[1] < 40:
                    return ()
                return (self.box,)

        detector.profile = StubCascade((5, 5, 30, 30))
        gray = np.zeros((160, 320), np.uint8)
        detector._last_frontal_box = None
        detector.profile_tracker = True  # 只扫正脸框周边（这里没有正脸，走中心 ROI）
        boxes = detector._scan_profiles(gray)
        self.assertEqual(len(boxes), 2, "正跑 + 镜像各一次")
        # 中心 ROI 左边界
        crop_w = int(320 * 0.55)
        left = (320 - crop_w) // 2
        widths = {box[2] for box in boxes}
        self.assertEqual(widths, {30})
        xs = sorted(box[0] for box in boxes)
        # 正跑：left+5；镜像：left + (roi_w - 5 - 30)
        self.assertEqual(xs[0], left + 5)
        self.assertEqual(xs[1], left + (crop_w - 5 - 30))

    def test_downscaled_profile_box_is_scaled_back_to_full_size(self):
        """profile_width 降采样后，框的坐标要按倍数还原，不能直接当原图坐标用。"""
        from opi_host.vision import MultiDetector

        detector = MultiDetector(320, 1.5, profile_scan=True, profile_min_face_size=8,
                                 profile_width=160, confirm_frames=1)
        detected_sizes = []

        class StubCascade:
            def detectMultiScale(self, work, scale, neighbors, minSize=None):
                detected_sizes.append(work.shape)
                return ((4, 4, 10, 10),)

        detector.profile = StubCascade()
        detector._last_frontal_box = None
        detector.profile_tracker = True
        gray = np.zeros((160, 320), np.uint8)
        boxes = detector._scan_profiles(gray)
        crop_w = int(320 * 0.55)
        roi_w = crop_w
        expected_scale = roi_w / float(max(8, int(roi_w / 2)))
        self.assertTrue(any(abs(box[2] - int(round(10 * expected_scale))) <= 1 for box in boxes))

    def test_stabilizer_requires_two_frames(self):
        from opi_host.vision import FrameStabilizer

        stabilizer = FrameStabilizer(confirm_frames=2)
        self.assertEqual(stabilizer.confirm([(10, 10, 40, 40)], now=0.0), [])
        confirmed = stabilizer.confirm([(12, 11, 40, 40)], now=0.1)
        self.assertEqual(len(confirmed), 1)

    def test_stabilizer_same_box_matches_by_iou(self):
        from opi_host.vision import FrameStabilizer

        stabilizer = FrameStabilizer(confirm_frames=2)
        stabilizer.confirm([(0, 0, 50, 50)], now=0.0)
        self.assertEqual(stabilizer.confirm([(200, 200, 50, 50)], now=0.1), [],
                         "换位置的新框不能借助旧轨迹通过确认")

    def test_timings_are_populated(self):
        from opi_host.vision import MultiDetector

        detector = MultiDetector(160, 1.5, profile_scan=False)
        frame = np.zeros((120, 160, 3), np.uint8)
        detector.detect(frame)
        self.assertIn("frontal", detector.timings)
        self.assertGreaterEqual(detector.timings["total"], 0.0)


if __name__ == "__main__":
    unittest.main()
