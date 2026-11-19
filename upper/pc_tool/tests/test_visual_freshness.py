"""A cached exposure cannot authorize additional MCU microsteps or a late move."""
import unittest

from core.protocol import c30d
from links.base import LinkConfig
from links.gimbal_serial import GimbalLink, GimbalParams
from tests import test_c30d_v2 as wire_fixtures


def valid_errors(writes):
    return [p for p in writes if p[0] == c30d.ERR_FRAME_HEAD and p[5] & 1]


class VisualFreshnessTest(unittest.TestCase):
    def setUp(self):
        self.clock = 100.0

    def ready_link(self, version=(1, 4), **params):
        wire = wire_fixtures.Wire()
        link = GimbalLink(LinkConfig(port='fake'), GimbalParams(auto_scan=False, **params),
                          clock=lambda: self.clock)
        link._transport = wire
        link.on_connected()
        wire.inbox.extend(wire_fixtures.hello(version=version) + wire_fixtures.status())
        link.io_cycle()
        self.assertTrue(link.ready())
        return link, wire

    def test_heartbeats_do_not_repeat_a_valid_visual_frame(self):
        link, wire = self.ready_link()
        begin = len(wire.writes)
        link.set_visual_error(40, 10, source_at=self.clock, source_id=1)
        link.io_cycle()
        for instant in (100.11, 100.22):
            self.clock = instant
            link.io_cycle()
        self.assertEqual(valid_errors(wire.writes[begin:]), [c30d.build_error_frame(40, 10)])
        self.assertEqual(wire.writes[-2:], [c30d.build_hello_frame()] * 2)

    def test_new_exposure_with_identical_coordinates_is_sent(self):
        link, wire = self.ready_link()
        begin = len(wire.writes)
        for sequence in (1, 2):
            link.set_visual_error(40, 10, source_at=self.clock, source_id=sequence)
            link.io_cycle()
            self.clock += .05
        self.assertEqual(len(valid_errors(wire.writes[begin:])), 2)

    def test_expiry_is_enforced_before_the_next_heartbeat(self):
        link, wire = self.ready_link()
        link.set_visual_error(40, 10, max_age=.15)
        link.io_cycle()
        self.clock += .11
        link.io_cycle()
        self.assertEqual(wire.writes[-1], c30d.build_hello_frame())
        self.clock += .041
        link.io_cycle()
        self.assertEqual(wire.writes[-1], c30d.build_error_frame(40, 10, valid=False))

    def test_source_capture_time_caps_the_deadline(self):
        link, wire = self.ready_link()
        link.set_visual_error(40, 10, source_at=self.clock-.22, max_age=.3, source_id=1)
        link.io_cycle()
        self.assertAlmostEqual(link._target_until, 100.08)
        self.clock += .081
        link.io_cycle()
        self.assertEqual(wire.writes[-1], c30d.build_error_frame(40, 10, valid=False))

    def test_repeated_exposure_does_not_renew_its_deadline(self):
        link, wire = self.ready_link()
        begin = len(wire.writes)
        link.set_visual_error(40, 10, source_at=self.clock, source_id=1, max_age=.15)
        link.io_cycle()
        deadline = link._target_until
        self.clock += .11
        # An imprecise caller may recompute a slightly different source time;
        # exposure identity still prevents the same capture being renewed.
        link.set_visual_error(40, 10, source_at=self.clock-.10, source_id=1, max_age=.3)
        link.io_cycle()
        self.assertEqual(link._target_until, deadline)
        self.assertEqual(len(valid_errors(wire.writes[begin:])), 1)
        self.clock += .05
        link.io_cycle()
        self.assertFalse(wire.writes[-1][5] & 1)

    def test_older_exposure_cannot_replace_a_newer_pending_error(self):
        link, wire = self.ready_link()
        link.set_visual_error(30, 10, source_at=self.clock, source_id=2)
        link.set_visual_error(-80, -50, source_at=self.clock-.05, source_id=1)
        link.io_cycle()
        self.assertEqual(wire.writes[-1], c30d.build_error_frame(30, 10))

    def test_already_expired_or_future_exposure_is_not_enabled(self):
        for capture in (99.5, 100.5):
            link, wire = self.ready_link()
            begin = len(wire.writes)
            link.set_visual_error(30, 10, source_at=capture, source_id=1)
            link.io_cycle()
            self.assertFalse(valid_errors(wire.writes[begin:]))
            self.assertFalse(link._enable)

    def test_resume_restores_current_setup_before_latest_error(self):
        link, wire = self.ready_link(version=(1, 22), pan_pid=(.65, 0, .025),
                                     tilt_pid=(.55, 0, 0), microstep_pulses=(52, 51, 50, 49))
        # STOP intentionally discards even a partially sent setup queue.
        link.io_cycle()
        link.stop_motion()
        self.assertFalse(link._commands)
        link.params.microstep_pulses = (53, 52, 51, 50)
        link.resume_tracking()
        begin = len(wire.writes)
        for sequence in range(1, 11):
            self.clock += .01
            link.set_visual_error(sequence, -sequence, source_at=self.clock, source_id=sequence)
            link.io_cycle()
            if sequence < 10:
                self.assertFalse(valid_errors(wire.writes[begin:]))
        self.assertEqual(valid_errors(wire.writes[begin:]), [c30d.build_error_frame(10, -10)])
        setup = [p for p in wire.writes[begin:] if p[:2] == bytes((0xC5, 0x18))]
        self.assertEqual(setup, [c30d.build_microstep_config_frame(i, 53-i, .4) for i in range(4)])
        self.assertEqual(link._microstep_sent_mask, 0x0F)

    def test_setup_delay_never_resurrects_an_expired_exposure(self):
        link, wire = self.ready_link(version=(1, 22), pan_pid=(.65, 0, .025),
                                     tilt_pid=(.55, 0, 0), microstep_pulses=(52, 52, 52, 52))
        link.stop_motion()
        link.resume_tracking()
        begin = len(wire.writes)
        link.set_visual_error(30, 10, source_at=self.clock, source_id=1, max_age=.03)
        for _ in range(10):
            self.clock += .01
            link.io_cycle()
        self.assertTrue(link.snapshot()['microstep_configured'])
        self.assertFalse(valid_errors(wire.writes[begin:]))

    def test_final_setup_write_rechecks_the_capture_deadline(self):
        link, wire = self.ready_link(version=(1, 22), microstep_pulses=(52, 52, 52, 52))
        link.stop_motion()
        link.resume_tracking()
        original_write = wire.write
        def delayed_write(payload):
            result = original_write(payload)
            if payload[:2] == bytes((0xC5, 0x18)) and payload[2:4] == b'\x00\x03':
                self.clock += .05
            return result
        wire.write = delayed_write
        begin = len(wire.writes)
        link.set_visual_error(30, 10, source_at=self.clock, source_id=1, max_age=.04)
        for _ in range(4):
            link.io_cycle()
        self.assertTrue(link.snapshot()['microstep_configured'])
        self.assertFalse(valid_errors(wire.writes[begin:]))
        self.assertEqual(wire.writes[-1], c30d.build_error_frame(30, 10, valid=False))


if __name__ == '__main__':
    unittest.main()
