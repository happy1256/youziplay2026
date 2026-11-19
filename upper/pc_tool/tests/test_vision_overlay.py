"""人脸框绘制：不改图像尺寸、框不越界、只画最大脸时只画一个。"""
import unittest
from unittest.mock import patch

import numpy as np

from app.services.vision import FaceEntry, draw_detections

try:
    import cv2
except Exception:  # pragma: no cover
    cv2 = None


def canvas(width=320, height=180):
    return np.zeros((height, width, 3), dtype=np.uint8)


@unittest.skipIf(cv2 is None, "需要 OpenCV")
class DrawDetectionsTest(unittest.TestCase):
    def test_size_unchanged_and_boxes_drawn(self):
        image = canvas()
        before = image.copy()
        entries = [FaceEntry(box=(20, 20, 80, 80), score=0.91, name="张三", owner_id="123", is_owner=True, recognized=True)]
        out = draw_detections(image, entries, show_names=True)
        self.assertIs(out, image)
        self.assertEqual(image.shape, before.shape)
        self.assertGreater(int((image != before).sum()), 0, "应该画上了东西")

    def test_out_of_range_boxes_are_clamped(self):
        image = canvas()
        entries = [
            FaceEntry(box=(-50, -50, 40, 40)),
            FaceEntry(box=(300, 170, 500, 500)),
        ]
        draw_detections(image, entries, show_names=False)
        self.assertEqual(image.shape, (180, 320, 3))
        # 角落应被画到（钳制后仍然可见），且没有越界崩溃
        self.assertGreater(int(image[:3, :3].sum()), 0)
        self.assertGreater(int(image[-3:, -3:].sum()), 0)

    def test_only_largest_keeps_one_box(self):
        image = canvas(320, 180)
        entries = [
            FaceEntry(box=(10, 10, 20, 20), is_owner=True, recognized=True, score=0.9),
            FaceEntry(box=(100, 40, 120, 120), is_owner=True, recognized=True, score=0.8),
        ]
        draw_detections(image, entries, show_names=False, only_largest=True)
        # 小框区域（10,10）不该被画到
        self.assertEqual(int(image[10:30, 10:30].sum()), 0)
        self.assertGreater(int(image[40:160, 100:220].sum()), 0)

    def test_empty_entries_is_noop(self):
        image = canvas()
        before = image.copy()
        draw_detections(image, [], show_names=True)
        self.assertEqual(int((image != before).sum()), 0)

    def test_ascii_only_names_do_not_crash(self):
        image = canvas()
        entries = [FaceEntry(box=(10, 10, 60, 60), name="owner-01", score=0.5, is_owner=True, recognized=True)]
        draw_detections(image, entries, show_names=True)
        self.assertEqual(image.shape, (180, 320, 3))

    def test_primary_priority_does_not_replace_or_prefix_the_resident_name(self):
        entry=FaceEntry(box=(10,30,60,60),name='resident',score=.8,is_owner=True,
                        recognized=True,is_primary=True,geometry_id=1)
        with patch('app.services.vision.cv2.putText') as put:
            draw_detections(canvas(),[entry],show_names=True)
        self.assertEqual(put.call_args.args[1],'resident 0.8')


if __name__ == "__main__":
    unittest.main()
