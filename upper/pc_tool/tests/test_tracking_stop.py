"""Stop must win the cached-frame publication race and flush queued enables."""
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock
from app.services.control import ControlService
from core.config import Config
from core.protocol import c30d
from tests.test_c30d_v2 import ProtocolV2Test


class StopTrackingTest(unittest.TestCase):
    def test_visual_updates_replace_the_latest_slot_instead_of_queueing_motion(self):
        fixture=ProtocolV2Test();link,wire=fixture.ready_link()
        before=len(wire.writes)
        for i in range(100):link.set_visual_error(i,-i)
        link.io_cycle()
        self.assertEqual(wire.writes[before:],[c30d.build_error_frame(99,-99)])

    def test_manual_move_rearms_the_next_stop(self):
        service=ControlService(Config());stop=Mock()
        service.gimbal=SimpleNamespace(tracking=False,stop_motion=stop,set_pose=Mock(),
                                       pose=lambda:{'pan':0,'tilt':0})
        service.stop_tracking();service.stop_tracking();self.assertEqual(stop.call_count,1)
        service.set_pose(3,0);service.stop_tracking();self.assertEqual(stop.call_count,2)

    def test_stop_synchronously_revokes_publish_and_joins_once(self):
        service=ControlService(Config())
        entered=threading.Event();unblock=threading.Event();stopped=threading.Event()
        writes=[]
        def sample():
            entered.set();unblock.wait(.5)
            return [SimpleNamespace(box=(400,100,80,80))],10,False,1,(480,640)
        link=SimpleNamespace(ready=lambda:True,tracking=False,
            supports_visual_controls=lambda:False,pose=lambda:{'pan':0,'tilt':0},
            set_visual_error=lambda *a,**kw:writes.append((a,kw)),
            stop_motion=Mock(side_effect=stopped.set))
        service.gimbal=link
        camera=SimpleNamespace(latest_with_age=lambda:(SimpleNamespace(shape=(480,640,3)),.01))
        vision=SimpleNamespace(analyzer_running=True,latest_tracking_sample=sample)
        self.assertTrue(service.start_tracking(camera,vision));self.assertTrue(entered.wait(.5))
        stopper=threading.Thread(target=service.stop_tracking);started=time.monotonic();stopper.start()
        self.assertTrue(stopped.wait(.5));unblock.set();stopper.join(.5)
        self.assertFalse(stopper.is_alive());self.assertFalse(service.tracking)
        self.assertFalse(link.tracking);self.assertEqual(writes,[])
        self.assertLess(time.monotonic()-started,1)
        service.stop_tracking();link.stop_motion.assert_called_once()

    def test_one_stop_frame_flushes_enables_and_explicit_start_recovers(self):
        fixture=ProtocolV2Test();link,wire=fixture.ready_link()
        link.firmware_version='1.16'
        link.set_search(True);link.set_visual_error(80,40)
        before=len(wire.writes)
        self.assertTrue(link.stop_motion());link.stop_motion()
        self.assertEqual(wire.writes[before:],[c30d.build_hold_frame(0,0)])
        for _ in range(3):
            link.set_search(True);link.set_visual_error(99,99);link.io_cycle()
        self.assertEqual(wire.writes[before:],[c30d.build_hold_frame(0,0)])
        self.assertFalse(link._commands);self.assertFalse(link.tracking)
        link.resume_tracking();link.set_visual_error(20,10);link.io_cycle()
        self.assertEqual(wire.writes[-1],c30d.build_error_frame(20,10))

    def test_blocked_tracking_cleanup_never_freezes_the_caller(self):
        service=ControlService(Config());release=threading.Event();entered=threading.Event()
        link=SimpleNamespace(ready=lambda:True,tracking=False,
            supports_visual_controls=lambda:False,pose=lambda:{'pan':0,'tilt':0},
            set_visual_error=lambda *a,**kw:None,stop_motion=Mock())
        service.gimbal=link
        camera=SimpleNamespace(latest_with_age=lambda:(SimpleNamespace(shape=(480,640,3)),.01))
        def sample():entered.set();release.wait(2);return [],0,True,1,(480,640)
        vision=SimpleNamespace(analyzer_running=True,latest_tracking_sample=sample)
        self.assertTrue(service.start_tracking(camera,vision));self.assertTrue(entered.wait(.5))
        started=time.monotonic();service.stop_tracking()
        self.assertLess(time.monotonic()-started,.6);link.stop_motion.assert_called_once()
        self.assertTrue(service._tracking_info.get('stopping'))
        release.set();service._track_reaper.join(1);self.assertFalse(service.tracking)

    def test_stopped_link_keeps_only_non_motion_hello_heartbeats(self):
        fixture=ProtocolV2Test();link,wire=fixture.ready_link()
        link.stop_motion();before=len(wire.writes)
        for _ in range(4):
            fixture.now+=.11;link.io_cycle()
        self.assertTrue(wire.writes[before:])
        self.assertTrue(all(frame==c30d.build_hello_frame() for frame in wire.writes[before:]))

if __name__=='__main__':unittest.main()
