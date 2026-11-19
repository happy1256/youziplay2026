"""V4 语音模块协议：切帧、粘包、半包、噪声。"""
import unittest

from core.protocol import v4


class V4ProtocolTest(unittest.TestCase):
    def test_command_table_is_44(self):
        self.assertEqual(len(v4.COMMANDS), 44)
        self.assertEqual(len(v4.BY_ID), 44)

    def test_pack(self):
        for cmd_id in v4.BY_ID:
            self.assertEqual(v4.pack(cmd_id), bytes((0xAA, 0x55, 0x00, cmd_id, 0xFB)))
        with self.assertRaises(ValueError):
            v4.pack(0x99)

    def test_sticky(self):
        buf = bytearray(v4.pack(0x01) + v4.pack(0x2C))
        self.assertEqual(v4.parse_stream(buf), [0x01, 0x2C])
        self.assertEqual(len(buf), 0)

    def test_half_frame(self):
        buf = bytearray(b"\xaa\x55")
        self.assertEqual(v4.parse_frames(buf), [])
        buf.extend(b"\x00\x0e\xfb")
        self.assertEqual([cid for cid, _ in v4.parse_frames(buf)], [0x0E])

    def test_noise_between_frames(self):
        buf = bytearray(b"\x00\xff" + v4.pack(0x05) + b"\x11" + v4.pack(0x06))
        self.assertEqual(v4.parse_stream(buf), [0x05, 0x06])

    def test_unknown_command_name(self):
        self.assertTrue(v4.name_of(0x99).startswith("未知"))


if __name__ == "__main__":
    unittest.main()
