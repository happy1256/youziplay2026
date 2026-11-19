import unittest

import numpy as np

from denseface_upgrade.pipeline import Pipeline


def points(span):
    data=np.zeros((478,3),dtype=np.float32)
    data[:468,0]=np.linspace(100,100+span,468)
    data[:468,1]=np.linspace(80,80+span,468)
    return data


class DenseLongRangeTest(unittest.TestCase):
    def pipeline(self):
        pipe=Pipeline.__new__(Pipeline)
        pipe.config={'detection_width':640,'long_range_detection_width':960,
                     'long_range_interval':2,'long_range_hold_frames':3,
                     'long_range_face_pixels':160}
        pipe._detect_seq=0;pipe._long_range_hold=0
        pipe.last_detection_width=0;pipe.long_range_active=False
        return pipe

    def test_high_resolution_retry_only_after_normal_scan_misses(self):
        pipe=self.pipeline();calls=[]
        def detect(_frame,width=None):
            calls.append(width)
            return [points(80)] if width==960 else []
        pipe._landmarks=detect
        frame=np.zeros((480,640,3),dtype=np.uint8)
        self.assertEqual(pipe._adaptive_landmarks(frame),[])
        found=pipe._adaptive_landmarks(frame)
        self.assertTrue(found)
        self.assertEqual(calls,[640,640,960])
        self.assertEqual(pipe._long_range_hold,3)
        self.assertTrue(pipe.long_range_active)

    def test_small_face_keeps_long_range_mode_without_extra_base_scan(self):
        pipe=self.pipeline();pipe._long_range_hold=2;calls=[]
        pipe._landmarks=lambda _frame,width=None:(calls.append(width) or [points(100)])
        found=pipe._adaptive_landmarks(np.zeros((480,640,3),dtype=np.uint8))
        self.assertTrue(found)
        self.assertEqual(calls,[960])
        self.assertEqual(pipe._long_range_hold,3)


if __name__=='__main__':unittest.main()
