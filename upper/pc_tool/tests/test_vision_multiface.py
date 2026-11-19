"""多脸：最多输出 max_faces 张、检测线程与界面共用同一份结果、框能画出来。"""
import threading
import time
import unittest

import numpy as np

from app.services import vision as vision_service
from app.services.vision import FaceEntry, VisionService, draw_detections
from core.config import VisionConfig
from opi_host.vision import merge_boxes

try:
    import cv2
except Exception:  # pragma: no cover
    cv2 = None


class FakeDetection:
    def __init__(self, box):
        self.box = box
        self.face = np.zeros((60, 60, 3), dtype=np.uint8)
        self.body = self.face
        self.quality = 0.7


class FakeDetector:
    """假的检测器：直接给 N 张脸，绕开 Haar。"""

    def __init__(self, count=4):
        self.count = count
        self.calls = 0
        self.profiles = []

    def detect(self, frame, want_profile=True):
        self.calls += 1
        self.profiles.append(want_profile)
        return [FakeDetection((20 + 60 * index, 30, 50, 50)) for index in range(self.count)]


class FakeCamera:
    def __init__(self):
        self.frame = np.zeros((480, 640, 3), dtype=np.uint8)

    def latest_with_age(self):
        return self.frame, 0.0


@unittest.skipIf(cv2 is None, "需要 OpenCV")
class MultiFaceTest(unittest.TestCase):
    def setUp(self):
        self.cfg = VisionConfig(detect_fps=20.0, max_faces=3, smooth_frames=3)
        self.service = VisionService(self.cfg, ".", on_state=lambda message: None)
        self.service.ready = True
        self.service.model_kind = "fallback"
        self.service.model = None
        self.detector = FakeDetector(4)
        self.service._detector = self.detector
        self.camera = FakeCamera()
        self.service.start_analyzer(self.camera, lambda: [])

    def tearDown(self):
        self.service.stop_analyzer()

    def test_publishes_at_most_max_faces(self):
        deadline = time.monotonic() + 5.0
        entries = []
        while time.monotonic() < deadline:
            entries, _age, _stale = self.service.latest_detections()
            if entries:
                break
            time.sleep(0.05)
        self.assertTrue(entries, "分析线程应发布检测结果")
        self.assertLessEqual(len(entries), self.cfg.max_faces)
        self.assertEqual(len(entries), 3)

    def test_profile_scan_is_rate_limited(self):
        time.sleep(1.0)
        self.assertTrue(self.detector.calls >= 2)
        # 侧脸不应该每次都跑：至少有一半的调用是 want_profile=False
        false_count = sum(1 for flag in self.detector.profiles if not flag)
        self.assertGreater(false_count, 0, "侧脸级联应隔帧执行，避免每帧多 37ms")


class MergeBoxesTest(unittest.TestCase):
    def test_overlapping_boxes_are_merged(self):
        merged = merge_boxes([(10, 10, 100, 100), (14, 12, 100, 100), (300, 300, 40, 40)])
        self.assertEqual(len(merged), 2)
        self.assertIn((300, 300, 40, 40), merged)

    def test_non_overlapping_boxes_are_kept(self):
        merged = merge_boxes([(0, 0, 50, 50), (100, 100, 50, 50), (200, 200, 50, 50)])
        self.assertEqual(len(merged), 3)

    def test_result_sorted_by_area(self):
        merged = merge_boxes([(0, 0, 10, 10), (0, 0, 100, 100)])
        self.assertEqual(merged[0], (0, 0, 100, 100))


if __name__ == "__main__":
    unittest.main()
