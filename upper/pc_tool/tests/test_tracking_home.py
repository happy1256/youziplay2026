import time
import unittest
from types import SimpleNamespace
from pathlib import Path
from core.config import Config
from core.protocol import c30d
from app.services.control import ControlService
from app.services.tracking import FaceTargetSelector
from app.services.vision import VisionService, FaceEntry
from tests import test_c30d_v2 as v2


class TrackingHomeTest(unittest.TestCase):
    def test_quick_mcu_reset_clears_old_motion_before_feedback_timeout(self):
        helper=v2.ProtocolV2Test();link,wire=helper.ready_link()
        link.set_visual_error(80,40)
        helper.now+=.01
        boot=bytearray(v2.status());boot[11]=0x91
        boot[-2]=c30d.checksum(boot[1:-2])
        wire.inbox.extend(boot);link.io_cycle()
        self.assertFalse(link._visual_valid)
        self.assertFalse(link._enable)
        self.assertEqual(link.reset_count,1)
        self.assertEqual(link.handshake_state,'sent')
        self.assertEqual(wire.writes[-1],c30d.build_hello_frame())
        boot[11]=0xD1;boot[-2]=c30d.checksum(boot[1:-2])
        wire.inbox.extend(v2.hello()+boot);link.io_cycle()
        self.assertFalse(link.ready())
        self.assertTrue(link.snapshot()['home_active'])
        wire.inbox.extend(v2.status());link.io_cycle()
        self.assertTrue(link.ready())
        link.io_cycle()
        self.assertFalse(link.pose()['enable'])

    def test_new_larger_face_does_not_steal_existing_target(self):
        selector=FaceTargetSelector(.8)
        first=SimpleNamespace(box=(100,100,60,60))
        newcomer=SimpleNamespace(box=(400,50,180,180))
        self.assertIs(selector.choose([first],10,(480,640)),first)
        self.assertIs(selector.choose([newcomer,first],10.1,(480,640)),first)
        self.assertIsNone(selector.choose([newcomer],10.2,(480,640)))
        self.assertIs(selector.choose([newcomer],11,(480,640)),newcomer)

    def test_normalized_target_point_drives_both_axis_errors(self):
        cfg=Config();cfg.gimbal.smoothing=1;cfg.gimbal.target_x=.25;cfg.gimbal.target_y=.75
        service=ControlService(cfg)
        writes=[];iterations=[0]
        service.gimbal=SimpleNamespace(ready=lambda:True,tracking=False,
            set_visual_error=lambda *a,**kw:writes.append((a,kw)),
            pose=lambda:{'pan':0,'tilt':0},hold=lambda:None)
        service._track_stop=SimpleNamespace(is_set=lambda:iterations[0]>=1,
            wait=lambda _:iterations.__setitem__(0,iterations[0]+1))
        camera=SimpleNamespace(latest_with_age=lambda:(SimpleNamespace(shape=(480,640,3)),.01))
        vision=SimpleNamespace(analyzer_running=True,
            latest_tracking_sample=lambda:([SimpleNamespace(box=(280,200,80,80))],10,False,1,(480,640)))
        service._track_loop(camera,vision)
        self.assertEqual(writes[0][0],(80.,60.))
        self.assertEqual(service._tracking_info['target_point'],(.25,.75))
        self.assertEqual(service._tracking_info['face_center'],(.5,.5))

    def test_tracking_age_starts_at_camera_exposure_not_identity_completion(self):
        vision=VisionService(Config().vision,Path('.'))
        vision._publish_tracking([FaceEntry((10,10,50,50))],(480,640),time.monotonic()-.5)
        entries,age,stale,seq,shape=vision.latest_tracking_sample()
        self.assertTrue(stale);self.assertFalse(entries)
        self.assertGreaterEqual(age,500)
        self.assertEqual((seq,shape),(1,(480,640)))

    def test_geometry_is_published_before_identity_matching(self):
        vision=VisionService(Config().vision,Path('.'))
        vision.ready=True
        event=SimpleNamespace(stopped=False)
        event.is_set=lambda:event.stopped
        event.wait=lambda _:None
        vision._analyzer_stop=event
        vision._camera=SimpleNamespace(latest_with_age=lambda:(SimpleNamespace(shape=(480,640,3)),.01))
        vision.detect=lambda frame,**kwargs:[SimpleNamespace(box=(10,10,50,50),quality=1.)]
        def identity(*args):
            entries,_,stale,seq,_=vision.latest_tracking_sample()
            self.assertEqual(len(entries),1);self.assertEqual(seq,1);self.assertFalse(stale)
            event.stopped=True
        vision._attach_identities=identity
        # Exercise the geometry-before-handoff ordering without starting the
        # independent identity worker used by the production service.
        vision._offer_identity=lambda *args,**kwargs:identity()
        vision._record_events=lambda *a:None
        vision._analyze_loop()

    def test_cached_detection_is_sent_once_without_extending_target_lifetime(self):
        cfg=Config();cfg.gimbal.smoothing=1
        service=ControlService(cfg)
        writes=[];iterations=[0]
        service.gimbal=SimpleNamespace(ready=lambda:True,tracking=False,
            set_visual_error=lambda *a,**kw:writes.append((a,kw)),
            pose=lambda:{'pan':0,'tilt':0},hold=lambda:None)
        service._track_stop=SimpleNamespace(is_set=lambda:iterations[0]>=3,
            wait=lambda _:iterations.__setitem__(0,iterations[0]+1))
        camera=SimpleNamespace(latest_with_age=lambda:(SimpleNamespace(shape=(480,640,3)),.01))
        vision=SimpleNamespace(analyzer_running=True,
            latest_tracking_sample=lambda:([SimpleNamespace(box=(400,100,80,80))],10,False,7,(480,640)))
        service._track_loop(camera,vision)
        self.assertEqual(len(writes),1)
        self.assertEqual(writes[0][0],(60.,50.))
        self.assertEqual(service._tracking_info['updates'],1)


if __name__=='__main__':unittest.main()
