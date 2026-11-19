"""Small-face search keeps fresh source coordinates and a bounded native budget."""
import threading
import time
import unittest
from types import SimpleNamespace

import numpy as np

from app.services.tracking import CenteringError
from app.services.vision import VisionService
from core.config import GimbalConfig
from denseface_upgrade.pipeline import Pipeline


def mesh(x=50,y=40,span=70):
    result=np.zeros((478,3),dtype=np.float64)
    result[:,0]=np.linspace(x,x+span,478)
    result[:,1]=np.linspace(y,y+span,478)
    result[:,2]=np.linspace(-5,5,478)
    return result


class RegionSearchTest(unittest.TestCase):
    def pipeline(self):
        p=Pipeline.__new__(Pipeline)
        p.config=dict(detection_width=640,long_range_detection_width=960,
                      roi_tracking=True,roi_reacquire=True,roi_detection_width=512,
                      roi_full_interval=4,long_range_face_pixels=160)
        p._detect_seq=0;p._long_range_hold=0;p._roi_box=None;p._roi_scan_index=0
        return p

    def test_crop_points_map_back_to_original_frame_without_mutating_native_result(self):
        p=self.pipeline();original=mesh();p._landmarks=lambda *a:[original]
        found=p._region_landmarks(np.zeros((960,1280,3),dtype=np.uint8),(320,240,640,480))
        np.testing.assert_allclose(found[0][:,0],original[:,0]+320)
        np.testing.assert_allclose(found[0][:,1],original[:,1]+240)
        np.testing.assert_array_equal(found[0][:,2],original[:,2])
        np.testing.assert_array_equal(original,mesh())

    def test_lost_face_uses_one_center_crop_retry_not_960_and_nine_tiles(self):
        p=self.pipeline();calls=[]
        def detect(frame,width):
            calls.append((frame.shape,width))
            return [mesh()] if frame.shape[:2]==(480,640) else []
        p._landmarks=detect
        found=p._adaptive_landmarks(np.zeros((960,1280,3),dtype=np.uint8))
        self.assertEqual(len(calls),2)
        self.assertEqual(p.last_detection_region,(320,240,640,480))
        self.assertTrue(p.roi_active)
        self.assertAlmostEqual(found[0][0,0],370)

    def test_small_locked_face_skips_global_detection_except_refresh(self):
        p=self.pipeline();p._roi_box=(300,200,400,320);calls=[]
        p._landmarks=lambda frame,width:(calls.append(frame.shape) or [mesh()])
        p._adaptive_landmarks(np.zeros((960,1280,3),dtype=np.uint8))
        self.assertEqual(len(calls),1)
        self.assertEqual(calls[0][:2],(320,400))

    def test_global_refresh_falls_back_to_known_roi_if_small_face_is_missed(self):
        p=self.pipeline();p._detect_seq=3;p._roi_box=(300,200,400,320);calls=[]
        def detect(frame,width):
            calls.append(frame.shape)
            return [] if frame.shape[:2]==(960,1280) else [mesh()]
        p._landmarks=detect
        found=p._adaptive_landmarks(np.zeros((960,1280,3),dtype=np.uint8))
        self.assertEqual(len(found),1);self.assertEqual(len(calls),2)
        self.assertEqual(p.last_detection_region,(300,200,400,320))

    def test_roi_loss_does_not_trigger_three_native_calls_or_reuse_old_detection(self):
        p=self.pipeline();p._roi_box=(300,200,400,320);calls=[]
        p._landmarks=lambda frame,width:(calls.append(frame.shape) or [])
        self.assertEqual(p._adaptive_landmarks(np.zeros((960,1280,3),dtype=np.uint8)),[])
        self.assertEqual(len(calls),2);self.assertIsNone(p._roi_box)

    def test_search_tiles_cover_edges_without_invalid_crops(self):
        p=self.pipeline();regions=[p._next_search_region((960,1280)) for _ in range(9)]
        self.assertEqual(len(set(regions)),9)
        for x,y,w,h in regions:
            self.assertGreaterEqual(x,0);self.assertGreaterEqual(y,0)
            self.assertLessEqual(x+w,1280);self.assertLessEqual(y+h,960)
        self.assertIn((0,0,640,480),regions)
        self.assertIn((640,480,640,480),regions)

    def test_every_exposure_global_scan_preserves_new_entrant_with_primary_crop(self):
        p=self.pipeline();p.config['roi_global_each_frame']=True
        p._roi_box=(300,200,400,320);calls=[]
        def detect(frame,width):
            calls.append(frame.shape)
            return [mesh(850,400)] if frame.shape[:2]==(960,1280) else [mesh(40,30)]
        p._landmarks=detect
        found=p._adaptive_landmarks(np.zeros((960,1280,3),dtype=np.uint8))
        self.assertEqual(len(calls),2);self.assertEqual(len(found),2)
        self.assertEqual(found[0][0,0],340);self.assertEqual(found[1][0,0],850)

    def test_crop_and_global_duplicate_is_not_a_second_person(self):
        found=Pipeline._merge_regions([mesh(50,50),mesh(250,100)],[mesh(52,51)])
        self.assertEqual(len(found),2);self.assertEqual(found[0][0,0],52)


class SharedLandmarksTest(unittest.TestCase):
    def test_shared_landmarks_preserve_exposure_age_and_stale_samples_are_not_usable(self):
        vision=VisionService.__new__(VisionService)
        vision._entry_lock=threading.Lock()
        vision.cfg=SimpleNamespace(detect_max_age_ms=300)
        sample=SimpleNamespace(landmarks=mesh())
        vision._publish_landmarks([sample],(960,1280),time.monotonic()-.1,42)
        samples,age,stale,seq,shape=vision.latest_landmark_sample()
        self.assertIs(samples[0],sample);self.assertGreaterEqual(age,99)
        self.assertFalse(stale);self.assertEqual(seq,42);self.assertEqual(shape,(960,1280))
        vision._publish_landmarks([sample],(960,1280),time.monotonic()-.4,43)
        samples,age,stale,seq,shape=vision.latest_landmark_sample()
        self.assertEqual(samples,[]);self.assertTrue(stale)

    def test_no_source_frame_clears_liveness_sample(self):
        vision=VisionService.__new__(VisionService)
        vision._entry_lock=threading.Lock();vision.cfg=SimpleNamespace(detect_max_age_ms=300)
        vision._publish_landmarks([], (0,0),0.,None)
        samples,age,stale,seq,shape=vision.latest_landmark_sample()
        self.assertEqual(samples,[]);self.assertTrue(stale);self.assertEqual(shape,(0,0))


class FineCenteringTest(unittest.TestCase):
    def test_sub_degree_error_is_no_longer_suppressed_by_two_percent_host_gate(self):
        cfg=GimbalConfig(tolerance_x=.004,tolerance_y=.008)
        controller=CenteringError()
        center=(.51*1280,.515*960)
        error,raw=controller.update(center,center,(960,1280),cfg)
        self.assertNotEqual(error[0],0);self.assertNotEqual(error[1],0)
        self.assertAlmostEqual(abs(error[0]),3.2)
        error,_=controller.update((640,480),center,(960,1280),cfg)
        self.assertEqual(error,(0,0))


if __name__=='__main__':unittest.main()
