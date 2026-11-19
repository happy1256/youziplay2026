"""C30D 8 字节协议：字节序、校验、限位、饱和、拼帧重同步。"""
import struct
import unittest

from core.protocol import c30d


def make_status(pan_raw, tilt_raw, status):
    body = struct.pack(">BBhhHHBH", 10, 1, pan_raw, tilt_raw, 1500, 1500, status, 12000)
    return bytes((c30d.STATUS_HEAD,)) + body + bytes((c30d.checksum(body), c30d.FRAME_TAIL))


def make_stats(rx, err, status=0):
    body = struct.pack(">IHHB", 10, rx, err, status)
    return bytes((c30d.STATS_HEAD,)) + body + bytes((c30d.checksum(body), c30d.FRAME_TAIL))


class DownlinkFrameTest(unittest.TestCase):
    def test_center_frame_is_fixed(self):
        self.assertEqual(c30d.build_center_frame(), bytes.fromhex("AA000000000202 BB".replace(" ", "")))
        self.assertTrue(c30d.build_center_frame()[5] & c30d.FLAG_CENTER)
        self.assertFalse(c30d.build_center_frame()[5] & c30d.FLAG_ENABLE)

    def test_big_endian_and_001_deg_unit(self):
        frame = c30d.build_frame(12.34, -5.67, enable=True)
        pan_raw, tilt_raw, flag = struct.unpack(">hhB", frame[1:6])
        self.assertEqual(pan_raw, 1234)
        self.assertEqual(tilt_raw, -567)
        self.assertEqual(flag, c30d.FLAG_ENABLE)
        self.assertEqual(frame[0], 0xAA)
        self.assertEqual(frame[7], 0xBB)
        self.assertEqual(frame[6], 1234 >> 8 ^ 1234 & 0xFF ^ (tilt_raw >> 8 & 0xFF) ^ (tilt_raw & 0xFF) ^ flag)

    def test_checksum_matches_firmware_loop(self):
        frame = c30d.build_frame(30, -12.5)
        expected = 0
        for byte in frame[1:6]:
            expected ^= byte
        self.assertEqual(frame[6], expected)
        self.assertTrue(c30d.verify_frame(frame))

    def test_saturation_clamps_to_int16(self):
        frame = c30d.build_frame(4000, -4000)
        pan_raw, tilt_raw, _ = struct.unpack(">hhB", frame[1:6])
        self.assertEqual((pan_raw, tilt_raw), (32767, -32768))

    def test_hold_frame_has_no_flags(self):
        frame = c30d.build_hold_frame(10, 20)
        self.assertEqual(frame[5], 0x00)

    def test_clamp_angles_uses_firmware_limits(self):
        pan, tilt = c30d.clamp_angles(200, -200)
        self.assertEqual((pan, tilt), (90.0, -30.0))
        pan, tilt = c30d.clamp_angles(float("nan"), 10)
        self.assertEqual(pan, 0.0)

    def test_frame_length_and_tail(self):
        frame = c30d.build_frame(0, 0)
        self.assertEqual(len(frame), c30d.FRAME_LEN)
        self.assertFalse(c30d.verify_frame(frame[:-1] + b"\x00"))
        self.assertFalse(c30d.verify_frame(frame[:7]))


class UplinkParseTest(unittest.TestCase):
    def test_parse_status_with_noise_prefix(self):
        buf = bytearray(b"\x00\x13\x37" + make_status(1234, -567, 0x03))
        frames = c30d.parse_status(buf)
        self.assertEqual(len(frames), 1)
        self.assertAlmostEqual(frames[0].pan_deg, 12.34, places=3)
        self.assertAlmostEqual(frames[0].tilt_deg, -5.67, places=3)
        self.assertTrue(frames[0].link_online)
        self.assertTrue(frames[0].tracking)
        self.assertEqual(len(buf), 0)

    def test_parse_stats(self):
        buf = bytearray(make_stats(65535, 7, 0x01))
        frames = c30d.parse_stats(buf)
        self.assertEqual((frames[0].rx_frames, frames[0].rx_errors), (65535, 7))

    def test_payload_may_contain_head_bytes(self):
        # pan=0x5555 tilt=0x5656：payload 里合法出现 0x55/0x56，必须靠长度而不是扫描帧头
        frame = make_status(0x5555, 0x5656, 0x00)
        buf = bytearray(frame + frame)
        frames = c30d.parse_status(buf)
        self.assertEqual(len(frames), 2)
        self.assertEqual(len(buf), 0)


class FrameAssemblerTest(unittest.TestCase):
    def setUp(self):
        self.asm = c30d.FrameAssembler()

    def test_half_frame_then_rest(self):
        frame = make_status(100, 200, 0x01)
        self.assertEqual(self.asm.feed(frame[:3]), [])
        self.assertEqual(len(self.asm.feed(frame[3:])), 1)

    def test_sticky_frames(self):
        frames = [make_status(i, -i, 0) for i in (1, 2, 3)]
        out = self.asm.feed(b"".join(frames))
        self.assertEqual([head for head, _ in out], [c30d.STATUS_HEAD] * 3)

    def test_recovers_within_one_frame_after_noise(self):
        good = make_status(10, 20, 0x01)
        corrupt = bytearray(good)
        corrupt[-2] ^= 0xFF  # 故意打坏校验
        out = self.asm.feed(bytes(corrupt) + good)
        self.assertEqual(len(out), 1)
        self.assertGreaterEqual(self.asm.checksum_errors, 1)
        self.assertEqual(out[0][1], good)

    def test_pure_noise_is_dropped(self):
        self.assertEqual(self.asm.feed(b"\x00\x01\x02\x03"), [])
        self.assertEqual(self.asm.frames, 0)
        self.assertGreater(self.asm.noise_bytes, 0)

    def test_partial_frame_does_not_poison_next(self):
        frame = make_status(1, 2, 3)
        self.asm.feed(frame[:5])
        out = self.asm.feed(frame + frame)
        self.assertGreaterEqual(len(out), 1)
        self.assertEqual(out[-1][1], frame)


if __name__ == "__main__":
    unittest.main()
