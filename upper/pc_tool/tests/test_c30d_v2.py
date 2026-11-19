"""Protocol-v2 handshake gate, packet freshness, and frame-boundary regression tests."""
import struct
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from core.protocol import c30d
from links.base import LinkConfig
from links.gimbal_serial import GimbalLink, GimbalParams
from app.services.control import ControlService
from core.config import Config


def packet(head, body):
    return bytes((head,)) + body + bytes((c30d.checksum(body), 0x5C if head == 0x58 else 0xBB))


def hello(proto=2, caps=0x5F, version=(1, 4)):
    return packet(0x58, bytes((version[0], version[1], proto, caps, 0x2E, 0xE0)))


def status():
    # LF in seq and frame-head values in payload must not split a binary packet.
    return packet(0x55, struct.pack('>BBhhHHBH', 10, 1, 1234, -567, 1637, 1437, 0x51, 12000))


class Wire:
    is_open = True

    def __init__(self):
        self.writes, self.inbox = [], bytearray()

    def write(self, data):
        self.writes.append(bytes(data))
        return len(data)

    def read(self, size):
        data = bytes(self.inbox[:size])
        del self.inbox[:size]
        return data

    def close(self):
        self.is_open = False


class ProtocolV2Test(unittest.TestCase):
    def link(self):
        self.now = 100.0
        wire = Wire()
        link = GimbalLink(LinkConfig(port='fake'), GimbalParams(auto_scan=False),
                          clock=lambda: self.now)
        link._transport = wire
        link.on_connected()
        return link, wire

    def ready_link(self):
        link, wire = self.link()
        wire.inbox.extend(hello() + status())
        link.io_cycle()
        self.assertTrue(link.ready())
        return link, wire

    def test_all_uplink_types_bytewise_with_embedded_newline(self):
        stats = packet(0x56, struct.pack('>IHHB', 123, 55, 2, 0x51))
        error = packet(0x59, struct.pack('>BHHHH', 0x0A, 0, 2, 0, 3))
        parser = c30d.UplinkAssembler()
        events = []
        for byte in hello() + status() + stats + error:
            events += parser.feed(bytes((byte,)))
        self.assertEqual([type(e).__name__ for e in events],
                         ['HelloInfo', 'StatusFrame', 'StatsFrame', 'ErrorFrame'])
        self.assertEqual(events[0].protocol, '2')
        self.assertEqual(events[1].battery_mv, 12000)
        self.assertEqual(events[1].pan_us, 1637)
        self.assertEqual(events[2].uptime, 123)
        self.assertEqual(events[3].uart_errors, 3)

    def test_bad_checksum_then_good_frame_recovers(self):
        bad = bytearray(status())
        bad[-2] ^= 0xFF
        events = c30d.UplinkAssembler().feed(bytes(bad) + hello() + status())
        self.assertEqual(len(events), 2)

    def test_no_motion_until_binary_hello_and_live_status(self):
        link, wire = self.link()
        link.set_pose(20, 10)
        link.io_cycle()
        self.assertEqual(wire.writes[-1], c30d.build_hold_frame(0, 0))
        wire.inbox.extend(status())
        link.io_cycle()
        self.assertFalse(link.ready())
        wire.inbox.extend(hello())
        link.io_cycle()
        self.assertTrue(link.ready())

    def test_wrong_protocol_blocks_motion(self):
        link, wire = self.link()
        wire.inbox.extend(hello(proto=3) + status())
        link.io_cycle()
        self.assertEqual(link.handshake_state, 'incompatible')
        self.assertFalse(link.ready())

    def test_stale_visual_heartbeat_clears_valid_flag(self):
        link, wire = self.ready_link()
        link.set_visual_error(85, -171, confidence=90, max_age=0.15)
        link.io_cycle()
        frame = wire.writes[-1]
        self.assertEqual(frame, c30d.build_error_frame(85, -171, confidence=90))
        self.assertEqual(struct.unpack('>hh', frame[1:5]), (85, -171))
        self.now += 0.2
        link.io_cycle()
        self.assertEqual(wire.writes[-1][0], 0xAB)
        self.assertEqual(wire.writes[-1][5], 0)

    def test_reconnect_discards_old_pose_and_vision(self):
        link, wire = self.ready_link()
        link.set_pose(20, 10)
        link.on_connected()
        wire.inbox.extend(hello() + status())
        link.io_cycle()
        link.io_cycle()
        self.assertFalse(link.pose()['enable'])
        self.assertFalse(link._visual_valid)

    def test_v122_queues_and_sends_all_four_microstep_slots(self):
        self.now = 100.0
        wire = Wire()
        params = GimbalParams(auto_scan=False, microstep_pulses=(52, 51, 50, 49),
                              microstep_degrees=(.40, .41, .42, .43))
        link = GimbalLink(LinkConfig(port='fake'), params, clock=lambda: self.now)
        link._transport = wire
        link.on_connected()
        wire.inbox.extend(hello(version=(1,22)) + status())
        link.io_cycle()
        for _ in range(4):
            link.io_cycle()
        commands=[p for p in wire.writes if len(p)==10 and p[:2]==bytes((0xC5,0x18))]
        self.assertEqual(commands,[c30d.build_microstep_config_frame(i,52-i,.40+i*.01)
                                   for i in range(4)])
        self.assertTrue(link.snapshot()['microstep_configured'])

    def test_microstep_builder_rejects_unsafe_values(self):
        with self.assertRaises(ValueError):c30d.build_microstep_config_frame(4,52,.4)
        with self.assertRaises(ValueError):c30d.build_microstep_config_frame(0,61,.4)
        with self.assertRaises(ValueError):c30d.build_microstep_config_frame(0,52,2.1)
        self.assertEqual(c30d.build_microstep_config_frame(1,0,.4),
                         c30d.build_cmd_frame(0x18,1,0,0))

    def test_feedback_expiry_revokes_readiness(self):
        link, wire = self.ready_link()
        self.now += 0.7
        link.io_cycle()
        self.assertFalse(link.ready())
        self.assertEqual(wire.writes[-1], c30d.build_hold_frame(0, 0))

    def test_stop_and_probe_use_worker_owned_writes(self):
        link, wire = self.ready_link()
        n = len(wire.writes)
        link.probe()
        self.assertEqual(len(wire.writes), n)
        link.io_cycle()
        self.assertIn(c30d.build_hello_frame(), wire.writes[n:])
        link.stop()
        self.assertEqual(wire.writes[-1], c30d.build_error_frame(0, 0, valid=False))

    def test_control_uses_serial_without_loading_pca(self):
        cfg = Config()
        with patch('app.services.control.GimbalLink') as serial_link:
            service = ControlService(cfg)
            service.start_gimbal()
            serial_link.assert_called_once()
            serial_link.return_value.start.assert_called_once()

    def test_face_coordinates_scaled_once_and_y_flipped(self):
        cfg = Config()
        cfg.gimbal.smoothing = 1.0
        service = ControlService(cfg)
        calls = []
        service.gimbal = SimpleNamespace(ready=lambda: True, tracking=False,
            set_visual_error=lambda *a, **kw: calls.append((a, kw)),
            pose=lambda: {'pan': 0, 'tilt': 0}, hold=lambda: None)
        service._track_stop = SimpleNamespace(is_set=lambda: bool(calls), wait=lambda _: None)
        camera = SimpleNamespace(latest_with_age=lambda: (SimpleNamespace(shape=(480, 640, 3)), 0.01))
        vision = SimpleNamespace(analyzer_running=True,
            latest_detections=lambda: ([SimpleNamespace(box=(400, 100, 80, 80))], 10, False))
        service._track_loop(camera, vision)
        self.assertEqual(calls[0][0], (60.0, 50.0))
        self.assertTrue(calls[0][1]['valid'])


if __name__ == '__main__':
    unittest.main()
