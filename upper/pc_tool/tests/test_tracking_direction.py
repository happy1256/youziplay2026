import unittest
from types import SimpleNamespace
from app.services.control import ControlService
from core.config import Config
from app.services.tracking import DivergenceGuard

class DirectionGuardTest(unittest.TestCase):
    def test_a_person_moving_away_does_not_disable_normal_tracking(self):
        cfg=Config();cfg.gimbal.smoothing=1.;service=ControlService(cfg)
        calls=[];index=[0]
        def sample():
            x=(.65,.67,.69,.72)[min(index[0],3)]*640
            return [SimpleNamespace(box=(x-30,210,60,60))],10,False,index[0],(480,640)
        def publish(*a,**kw):calls.append((a,kw));index[0]+=1
        service.gimbal=SimpleNamespace(tracking=False,ready=lambda:True,set_visual_error=publish,
            pose=lambda:{'pan':0,'tilt':0})
        service._track_stop=SimpleNamespace(is_set=lambda:len(calls)>=4,wait=lambda _:None)
        camera=SimpleNamespace(latest_with_age=lambda:(SimpleNamespace(shape=(480,640,3)),.01))
        vision=SimpleNamespace(analyzer_running=True,latest_tracking_sample=sample)
        service._track_loop(camera,vision)
        self.assertEqual(len(calls),4);self.assertTrue(service._tracking_info['growing_error'])

    def test_growing_same_side_error_trips_but_convergence_and_crossing_do_not(self):
        guard=DivergenceGuard()
        self.assertEqual([guard.update(x,0) for x in (.15,.17,.19,.22)],[False,False,False,True])
        guard.reset()
        self.assertFalse(any(guard.update(x,0) for x in (.3,.25,.2,.15,.09,0)))
        guard.reset()
        self.assertFalse(any(guard.update(x,0) for x in (-.15,-.1,.1,.15)))
        guard.reset()
        self.assertTrue(any(guard.update(0,y) for y in (-.15,-.17,-.2,-.23)))

if __name__=='__main__':unittest.main()
