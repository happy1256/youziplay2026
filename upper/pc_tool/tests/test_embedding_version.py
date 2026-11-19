"""降级特征：新版 HOG 描述子要稳定、归一化，并带版本号（换算法必须重采）。"""
import unittest

import numpy as np

from opi_host import vision_embedding as ve

try:
    import cv2
except Exception:  # pragma: no cover
    cv2 = None


def fake_face(size=120, shift=0, bright=0):
    image = np.zeros((size, size, 3), dtype=np.uint8)
    cv2.ellipse(image, (size // 2 + shift, size // 2), (size // 3, size // 4), 0, 0, 360, (200, 170, 150), -1)
    cv2.circle(image, (size // 3 + shift, size // 2 - size // 8), size // 12, (40, 40, 40), -1)
    cv2.circle(image, (size // 2 + size // 8 + shift, size // 2 - size // 8), size // 12, (40, 40, 40), -1)
    cv2.ellipse(image, (size // 2 + shift, size // 2 + size // 5), (size // 5, size // 10), 0, 0, 180, (60, 60, 120), -1)
    if bright:
        image = np.clip(image.astype(np.int16) + bright, 0, 255).astype(np.uint8)
    return image


@unittest.skipIf(cv2 is None, "需要 OpenCV")
class FallbackEmbeddingTest(unittest.TestCase):
    def test_vector_is_512_and_normalized(self):
        vector = ve.embedding("fallback", None, fake_face())
        self.assertEqual(vector.size, 512)
        self.assertAlmostEqual(float(np.linalg.norm(vector)), 1.0, places=3)

    def test_version_is_declared(self):
        self.assertTrue(ve.EMBED_VERSION)

    def test_stable_under_small_shift_and_brightness(self):
        base = ve.embedding("fallback", None, fake_face())
        shifted = ve.embedding("fallback", None, fake_face(shift=6))
        bright = ve.embedding("fallback", None, fake_face(bright=25))
        # 旧像素描述子同人跨帧最低到 -0.17；新版即使平移 5% 尺寸也还有 0.8+
        threshold=0.70 if '未找到' in ve.reference_source() else 0.75
        self.assertGreater(float(np.dot(base, shifted)), threshold)
        self.assertGreater(float(np.dot(base, bright)), 0.9)

    def test_different_images_are_less_similar(self):
        first = ve.embedding("fallback", None, fake_face())
        other = np.zeros((120, 120, 3), dtype=np.uint8)
        cv2.rectangle(other, (10, 10), (100, 100), (255, 255, 255), -1)
        second = ve.embedding("fallback", None, other)
        self.assertLess(float(np.dot(first, second)), 0.99)


if __name__ == "__main__":
    unittest.main()
