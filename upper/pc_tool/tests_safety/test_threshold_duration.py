import tempfile,threading,time,unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
import numpy as np
from safety_yolov8.config import DEFAULTS
from safety_yolov8.detector import decode
from safety_yolov8.policy import Confirmations
from safety_yolov8.bridge import SafetyBridge
from safety_yolov8.ipc import atomic_json

class ThresholdDurationTest(unittest.TestCase):
    def test_class_threshold_and_review_band_are_applied_before_confirmation(self):
        classes={0:{'display_name':'pistol','min_confidence':.8,'review_low':.5},
                 1:{'display_name':'knife','min_confidence':.8}}
        raw=np.zeros((1,6,3),np.float32)
        raw[0,:,0]=[100,100,20,20,.7,.1]
        raw[0,:,1]=[300,100,20,20,.1,.79]
        raw[0,:,2]=[500,100,20,20,.1,.9]
        result=decode(raw,{0:'pistol',1:'knife'},classes,(640,640,3),1,0,0,dict(DEFAULTS))
        self.assertEqual(len(result),2)
        self.assertEqual(sum(row['review'] for row in result),1)
        self.assertEqual({row['class_id'] for row in result},{0,1})

    def test_three_frames_and_one_second_are_both_required(self):
        p=Confirmations(dict(DEFAULTS))
        d=dict(class_id=1,confidence=.9,box=[1,1,50,50])
        for index,t in enumerate((10.,10.1,10.2)):
            self.assertEqual(p.update([d],index,t,t),[])
        self.assertEqual(len(p.update([d],3,11.,11.)),1)
        self.assertEqual(p.update([d],4,11.5,11.5),[])
        p.update([],5,12.,12.)
        self.assertEqual(p.update([d],6,12.5,12.5),[])

    def test_review_events_are_persisted_without_audio(self):
        with tempfile.TemporaryDirectory() as tmp:
            b=SafetyBridge.__new__(SafetyBridge);b.cfg=dict(DEFAULTS);b.folder=Path(tmp)
            (b.folder/'outbox').mkdir();b.lock=threading.Lock();b.state={}
            b.app=SimpleNamespace(data=SimpleNamespace(has_event=lambda key:False,add_event=Mock(return_value=True)),
                                  tts=SimpleNamespace(enqueue=Mock()))
            atomic_json(b.folder/'outbox/r.json',dict(event_id='r',kind='weapon_review',confidence=.6,
                captured_at=time.monotonic(),class_id=0,display_name='pistol',image_path='r.jpg'))
            b._alerts(False);b.app.tts.enqueue.assert_not_called()
            self.assertEqual(b.app.data.add_event.call_args.kwargs['kind'],'weapon_review')

if __name__=='__main__':unittest.main()
