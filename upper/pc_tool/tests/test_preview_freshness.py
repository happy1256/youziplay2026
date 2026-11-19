import time,unittest
from types import SimpleNamespace
import numpy as np
from app.services.vision import FaceEntry,VisionService
from app.services.tracking import FaceTargetSelector
from core.config import VisionConfig
from denseface_upgrade.matching import TemporalMatcher
from denseface_upgrade.runtime import DenseRuntime

class PreviewFreshnessTest(unittest.TestCase):
    def setUp(self):self.service=VisionService(VisionConfig(detect_max_age_ms=300),'.')
    def test_geometry_draws_before_identity_and_uses_matching_exposure(self):
        frame=np.zeros((40,60,3),np.uint8);now=time.monotonic()
        entry=FaceEntry((10,10,15,20),geometry_id=1,is_primary=True)
        self.service._publish_tracking([entry],frame.shape[:2],now,frame=frame)
        image,entries,age,stale,seq=self.service.latest_preview_sample()
        self.assertIs(image,frame);self.assertFalse(stale);self.assertEqual(len(entries),1)
        self.assertEqual(entries[0].name,'');self.assertFalse(entries[0].recognized)
    def test_late_identity_never_moves_box_and_cannot_label_a_new_track(self):
        now=time.monotonic();frame=np.zeros((40,60,3),np.uint8)
        identity=FaceEntry((0,0,10,10),name='original',recognized=True,is_owner=True,geometry_id=1)
        self.service._publish([identity],(40,60),source_at=now-.4)
        self.service._publish_tracking([FaceEntry((12,5,10,10),geometry_id=1),FaceEntry((35,5,10,10),geometry_id=2)],(40,60),now,frame)
        _,entries,_,_,_=self.service.latest_preview_sample()
        self.assertEqual(entries[0].box,(12,5,10,10));self.assertEqual(entries[0].name,'original')
        self.assertEqual(entries[1].name,'');self.assertFalse(entries[1].is_owner)
        old,age,stale=self.service.latest_detections();self.assertTrue(stale);self.assertEqual(old,[])
    def test_actual_missing_face_and_expired_geometry_are_never_replaced_by_old_box(self):
        now=time.monotonic();frame=np.zeros((40,60,3),np.uint8)
        self.service._publish_tracking([],frame.shape[:2],now,frame)
        self.assertEqual(self.service.latest_preview_sample()[1],[])
        self.service._publish_tracking([FaceEntry((1,1,10,10))],frame.shape[:2],now-.4,frame)
        image,entries,_,stale,_=self.service.latest_preview_sample()
        self.assertIsNone(image);self.assertEqual(entries,[]);self.assertTrue(stale)
    def test_primary_id_prevents_new_larger_face_from_stealing_control(self):
        selector=FaceTargetSelector()
        first=FaceEntry((20,20,40,40),geometry_id=1,is_primary=True)
        new=FaceEntry((100,20,150,150),geometry_id=2,is_primary=False)
        self.assertIs(selector.choose([new,first],1,(480,640)),first)
        self.assertIsNone(selector.choose([new],1.1,(480,640)))
        new.is_primary=True;self.assertIs(selector.choose([new],2.2,(480,640)),new)
    def test_identity_votes_use_actual_job_exposure_not_newest_analyzer_frame(self):
        runtime=DenseRuntime.__new__(DenseRuntime);runtime.current_frame_id=999;runtime._notice_at=0
        runtime.gallery=lambda *a:[];runtime.matcher=TemporalMatcher()
        runtime.descriptor='test';runtime.pipeline=SimpleNamespace(last_ms=0)
        service=SimpleNamespace(_owner_source=None,_notify=lambda *a:None)
        runtime.attach(service,[],[],10,frame_id=10)
        self.assertEqual(runtime.matcher.last_frame_id,10)
    def test_new_geometry_id_cannot_inherit_old_identity_votes_at_same_location(self):
        matcher=TemporalMatcher();vector=np.zeros(128);vector[0]=1
        profiles=[dict(owner_id='one',name='person',vector=vector)]
        def detect(geom):return [dict(box=(10,10,50,50),vector=vector,geometry_id=geom)]
        for seq in range(3):result=matcher.update(detect(1),profiles,seq,now=seq*.1)
        self.assertEqual(result[0]['state'],'owner')
        result=matcher.update(detect(2),profiles,4,now=.4)
        self.assertEqual(result[0]['state'],'pending')

if __name__=='__main__':unittest.main()
