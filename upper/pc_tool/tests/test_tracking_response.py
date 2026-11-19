"""Fresh geometry, per-axis mounting and bounded calibration through one writer."""
import unittest
from types import SimpleNamespace
from core.config import GimbalConfig,Config
from core.protocol import c30d
from app.services.tracking import CenteringError
from app.services.control import ControlService
from tests import test_c30d_v2 as protocol_v2


class CenteringResponseTest(unittest.TestCase):
    def setUp(self):self.cfg=GimbalConfig(tolerance_x=.02,tolerance_y=.02)
    def error(self,raw,smooth=None,shape=(480,640)):
        return CenteringError().update(raw,smooth or raw,shape,self.cfg)[0]
    def test_four_image_directions_and_axes_remain_independent(self):
        for point,expected in (((400,240),(40,0)),((240,240),(-40,0)),
                               ((320,160),(0,40)),((320,320),(0,-40))):
            self.assertEqual(self.error(point),expected)
    def test_vertical_mount_flip_preserves_horizontal_direction(self):
        self.cfg.pan_sign=-1;self.cfg.tilt_sign=1
        self.assertEqual(self.error((400,160)),(-40,40))
    def test_small_offset_is_not_hidden_by_old_eight_percent_band(self):
        ex,ey=self.error((.53*640,.53*480))
        self.assertAlmostEqual(ex,9.6);self.assertAlmostEqual(ey,-7.2)
    def test_source_scaling_preserves_y_pixel_units_at_multiple_aspect_ratios(self):
        self.assertEqual(self.error((800,320),shape=(960,1280)),(40,40))
        self.assertEqual(self.error((800,200),shape=(720,1280)),(40,40))
    def test_raw_center_stops_without_waiting_for_filtered_center(self):
        self.assertEqual(self.error((320,240),smooth=(400,160)),(0,0))
    def test_crossing_never_keeps_the_old_smoothed_direction(self):
        ex,ey=self.error((280,280),smooth=(360,200))
        self.assertLess(ex,0);self.assertLess(ey,0)
    def test_small_boundary_jitter_does_not_restart_motor_repeatedly(self):
        controller=CenteringError()
        def step(x):return controller.update((x*640,240),(x*640,240),(480,640),self.cfg)[0][0]
        self.assertNotEqual(step(.54),0);self.assertEqual(step(.515),0)
        for x in (.52,.522,.524,.519):self.assertEqual(step(x),0)
        self.assertNotEqual(step(.53),0)


class CalibrationPulseTest(unittest.TestCase):
    def link(self):
        fixture=protocol_v2.ProtocolV2Test();link,wire=fixture.ready_link();link.firmware_version='1.20'
        link.stop_motion();return link,wire
    def test_one_mcu_timed_pulse_uses_existing_serial_writer_and_stop_latch(self):
        link,wire=self.link();before=len(wire.writes)
        link.calibration_pulse(1,12,120)
        self.assertEqual(wire.writes[before:],[c30d.build_cmd_frame(c30d.CMD_CALIBRATION_PULSE,1,12,120)])
        self.assertTrue(link._motion_stopped);self.assertFalse(link.tracking)
        link.stop_motion();self.assertEqual(wire.writes[-1],c30d.build_hold_frame(0,0))
        count=len(wire.writes);link.stop_motion();self.assertEqual(len(wire.writes),count)
    def test_out_of_bounds_pulses_are_rejected_before_writing(self):
        link,wire=self.link();before=len(wire.writes)
        for values in ((2,10,120),(1,21,120),(1,-21,120),(1,10,151),(1,10,19),(1,1.5,100)):
            with self.assertRaises(ValueError):link.calibration_pulse(*values)
        self.assertEqual(len(wire.writes),before)
    def test_calibration_is_rejected_on_old_firmware_or_running_tracking(self):
        link,_=self.link();link.firmware_version='1.18'
        with self.assertRaises(ValueError):link.calibration_pulse(1,12,120)
        link.firmware_version='1.20';link.resume_tracking()
        with self.assertRaises(ValueError):link.calibration_pulse(1,12,120)
    def test_ui_stop_can_cancel_a_pulse_started_after_already_stopping(self):
        service=ControlService(Config());service.gimbal,wire=self.link()
        service.stop_tracking();service.calibration_pulse(1,12,120)
        before=len(wire.writes);service.stop_tracking()
        self.assertEqual(wire.writes[before:],[c30d.build_hold_frame(0,0)])
        service.stop_tracking();self.assertEqual(len(wire.writes),before+1)


class EstimatedLimitTelemetryTest(unittest.TestCase):
    def test_outward_limit_is_explained_but_inward_recovery_is_not_blocked(self):
        service=ControlService(Config())
        service._track_thread=SimpleNamespace(is_alive=lambda:True)
        service._tracking_info={'valid':True,'error_px':(0,20)}
        axis=dict(estimated_deg=30.,min_deg=-30.,max_deg=30.,at_limit=True)
        service.gimbal=SimpleNamespace(snapshot=lambda:{'observation_fresh':True,
            'observation':{'axes':[dict(axis,at_limit=False),axis]}})
        info=service.snapshot()['tracking_info']
        self.assertEqual(info['blocked_axes'],['俯仰']);self.assertIn('非实测角度',info['status_reason'])
        service._tracking_info['error_px']=(0,-20)
        self.assertEqual(service.snapshot()['tracking_info']['blocked_axes'],[])


if __name__=='__main__':unittest.main()
