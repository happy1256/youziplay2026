import threading,unittest
from types import SimpleNamespace
from unittest.mock import Mock
from core.config import Config
from app.services.control import ControlService
from safety_yolov8.bridge import SafetyBridge
from safety_yolov8.config import DEFAULTS

class FaceOnlyTest(unittest.TestCase):
    def test_weapon_switch_cannot_produce_servo_error(self):
        for enabled in (False,True):
            service=ControlService(Config());link=SimpleNamespace(set_visual_error=Mock())
            bridge=SafetyBridge.__new__(SafetyBridge);bridge.cfg=dict(DEFAULTS,track_threat=enabled)
            bridge.app=SimpleNamespace(control=service)
            result={'captured_at':10.,'detections':[{'box':[100,50,150,150],'confidence':.99,'class_id':0}]}
            bridge._push_threat(result,10.1)
            self.assertFalse(service._publish_threat(link,service._fresh_threat(),(480,640)))
            link.set_visual_error.assert_not_called()

    def test_face_inside_tolerance_publishes_zero_not_search(self):
        service=ControlService(Config());done=threading.Event();calls=[]
        service._track_stop=done
        def publish(*a,**kw):calls.append((a,kw));done.set()
        service.gimbal=SimpleNamespace(tracking=False,ready=lambda:True,set_visual_error=publish,
            pose=lambda:{'pan':0,'tilt':0},set_search=Mock())
        camera=SimpleNamespace(latest_with_age=lambda:(SimpleNamespace(shape=(480,640,3)),.01))
        vision=SimpleNamespace(analyzer_running=True,latest_tracking_sample=lambda:
            ([SimpleNamespace(box=(300,210,60,60))],10,False,1,(480,640)))
        service._track_loop(camera,vision)
        self.assertEqual(calls[0][0],(0.,0.));service.gimbal.set_search.assert_not_called()

if __name__=='__main__':unittest.main()
