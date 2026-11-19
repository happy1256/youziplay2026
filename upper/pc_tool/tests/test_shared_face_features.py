import threading,time,unittest
from types import SimpleNamespace
from unittest.mock import Mock
import numpy as np
from app.services.vision import VisionService
from core.config import VisionConfig
from denseface_upgrade.pipeline import Pipeline,FaceSample,Quality

class SharedFeatureTest(unittest.TestCase):
    def test_same_sample_feature_is_computed_once_across_consumers(self):
        pipe=Pipeline.__new__(Pipeline);pipe.descriptor='actual-model';pipe.embed_lock=threading.RLock()
        pipe.recognizer=SimpleNamespace(feature=Mock(return_value=np.ones((1,128),np.float32)))
        frame=np.zeros((80,80,3),np.uint8)
        sample=FaceSample((0,0,60,60),np.ones((478,3)),Quality(ok=True),frame,
                          source_frame=frame,pipeline_descriptor='actual-model')
        threads=[threading.Thread(target=lambda:pipe.encode(sample)) for _ in range(3)]
        for thread in threads:thread.start()
        for thread in threads:thread.join(1)
        self.assertEqual(pipe.recognizer.feature.call_count,1)
        self.assertAlmostEqual(float(np.linalg.norm(sample.vector)),1,places=5)
    def test_another_model_cannot_reuse_a_cached_vector(self):
        pipe=Pipeline.__new__(Pipeline);pipe.descriptor='new';pipe.embed_lock=threading.RLock()
        pipe.recognizer=SimpleNamespace(feature=Mock(return_value=np.ones((1,128),np.float32)))
        sample=FaceSample((0,0,10,10),np.ones((478,3)),Quality(ok=True),np.ones((10,10,3)),
                          vector=np.ones(128),pipeline_descriptor='old')
        pipe.encode(sample);self.assertEqual(pipe.recognizer.feature.call_count,1)
    def test_shared_enrollment_refuses_mixed_exposure_publication(self):
        service=VisionService(VisionConfig(detect_max_age_ms=300),'.')
        now=time.monotonic();frame=np.zeros((80,80,3),np.uint8);sample=object()
        service._publish_tracking([],frame.shape[:2],now,frame)
        service._publish_landmarks([sample],frame.shape[:2],now-.1,1)
        self.assertTrue(service.latest_enrollment_sample()[3])
        service._publish_landmarks([sample],frame.shape[:2],now,2)
        image,samples,age,stale,exposure=service.latest_enrollment_sample()
        self.assertIs(image,frame);self.assertIs(samples[0],sample)
        self.assertFalse(stale);self.assertEqual(exposure,2)
        service._publish_landmarks([],frame.shape[:2],now-.5,3)
        self.assertTrue(service.latest_enrollment_sample()[3])

if __name__=='__main__':unittest.main()
