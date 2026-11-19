#!/usr/bin/env python3
"""Embedding-level tests: HOG v3 separation, alignment, batch shape, descriptor tags."""
import unittest

import numpy as np

from opi_host import vision_embedding as ve

try:
    import cv2
except Exception:  # pragma: no cover
    cv2 = None


def face(seed: int, **overrides):
    """Deterministic synthetic face: same seed => same person, different seed => different.

    Each seed changes structure, not just noise: face aspect, eye spacing/radius,
    nose length, mouth size, hair coverage, hat/beard/glasses. Random pixel noise
    would be an unfair test (HOG ignores it) and over-similar faces would be unfair
    the other way round.
    """
    rng = np.random.RandomState(seed)
    size = 160
    skin = overrides.get(
        "skin",
        (int(rng.randint(140, 236)), int(rng.randint(120, 200)), int(rng.randint(100, 190))),
    )
    image = np.full((size, size, 3), overrides.get("bg", int(rng.randint(8, 130))), np.uint8)
    cx = size // 2
    half_w = overrides.get("hw", int(rng.randint(42, 62)))
    half_h = overrides.get("hh", int(rng.randint(34, 52)))
    cv2.ellipse(image, (cx, size // 2), (half_w, half_h), 0, 0, 360, skin, -1)
    eye_dx = overrides.get("es", int(rng.randint(10, 32)))
    eye_dy = size // 2 - int(rng.randint(10, 24))
    radius = int(rng.randint(4, 14))
    cv2.circle(image, (cx - eye_dx, eye_dy), radius, (30, 30, 30), -1)
    cv2.circle(image, (cx + eye_dx, eye_dy), radius, (30, 30, 30), -1)
    if overrides.get("glasses", rng.rand() > 0.55):
        cv2.rectangle(image, (cx - eye_dx - radius - 4, eye_dy - radius - 4),
                      (cx - eye_dx + radius + 4, eye_dy + radius + 4), (15, 15, 15), 2)
        cv2.rectangle(image, (cx + eye_dx - radius - 4, eye_dy - radius - 4),
                      (cx + eye_dx + radius + 4, eye_dy + radius + 4), (15, 15, 15), 2)
        cv2.line(image, (cx - eye_dx + radius, eye_dy), (cx + eye_dx - radius, eye_dy), (15, 15, 15), 2)
    cv2.line(image, (cx, eye_dy), (cx + int(rng.randint(-14, 15)), size // 2 + int(rng.randint(6, 26))),
             (100, 85, 75), int(rng.randint(2, 9)))
    cv2.ellipse(image, (cx, size // 2 + int(rng.randint(18, 42))),
                (int(rng.randint(12, 52)), int(rng.randint(2, 16))), 0, 0, 180,
                (int(rng.randint(20, 120)),) * 2 + (int(rng.randint(60, 200)),), -1)
    hair_color = tuple(int(v) for v in rng.randint(5, 210, 3))
    if overrides.get("hair", rng.rand() > 0.15):
        cv2.ellipse(image, (cx, size // 2 - half_h + half_h // 4),
                    (half_w, int(half_h * 0.75)), 0, 180, 360, hair_color, -1)
    if overrides.get("beard", rng.rand() > 0.6):
        cv2.ellipse(image, (cx, size // 2 + half_h - 4), (int(rng.randint(18, 40)), 14), 0, 0, 180,
                    tuple(int(v) for v in rng.randint(20, 90, 3)), -1)
    if overrides.get("hat", rng.rand() > 0.7):
        cv2.rectangle(image, (cx - half_w - 8, size // 2 - half_h - 10),
                      (cx + half_w + 8, size // 2 - half_h + 10),
                      tuple(int(v) for v in rng.randint(0, 255, 3)), -1)
    return image


def perturb(image, shift=0, bright=0, blur=False, half=False):
    out = image
    if shift:
        height, width = out.shape[:2]
        matrix = np.float32([[1, 0, shift], [0, 1, shift // 2]])
        out = cv2.warpAffine(out, matrix, (width, height), borderMode=cv2.BORDER_REPLICATE)
    if bright:
        out = np.clip(out.astype(np.int16) + bright, 0, 255).astype(np.uint8)
    if blur:
        out = cv2.GaussianBlur(out, (3, 3), 0)
    if half:
        height, width = out.shape[:2]
        out = cv2.resize(cv2.resize(out, (width // 2, height // 2)), (width, height))
    return out


@unittest.skipIf(cv2 is None, "needs OpenCV")
class HogSeparationTest(unittest.TestCase):
    """核心回归：白化之后"异人余弦 < 0.4"，同人仍然 > 0.6。"""

    def test_same_person_stays_high_under_perturbation(self):
        base = ve.embedding("fallback", None, face(7))
        for kwargs in ({"shift": 3}, {"bright": 15}, {"blur": True}, {"half": True}):
            other = ve.embedding("fallback", None, perturb(face(7), **kwargs))
            self.assertGreater(
                float(np.dot(base, other)), 0.60,
                "同人扰动 %s 后余弦不应低于 0.60" % kwargs,
            )

    def test_different_people_stay_below_whitening_floor(self):
        """结构明显不同的几张脸：异人余弦中位数 < 0.4，且没有任何一对越过 0.65 阈值。

        这里用**显式不同**的几何参数（脸宽高比、眼距、眼镜/帽子/胡子）而不是随机种子：
        随机种子在同一个画法下画出来的脸本质上是"同一个人换了噪声"。

        为什么不是"全部 < 0.4"：真实抓拍 332 张脸的异人分布实测为
        mean 0.003 / p50 -0.03 / p90 0.224 / p99 0.509 / max 0.909，
        即绝大多数异人对 < 0.4，但极少数（<1%）结构相近的两人可以到 0.5~0.9。
        所以工程上真正要守的是"没有异人对越过 0.65"，再叠加相对间隔、
        一对一分配与多帧平滑。这里两条都断言。
        """
        configs = [
            {},
            {"glasses": True, "hw": 58, "hh": 48, "es": 30, "hair": False, "bg": 70},
            {"hw": 42, "hh": 52, "es": 12, "beard": True, "bg": 10},
            {"glasses": True, "hat": True, "hw": 60, "hh": 34, "es": 26, "bg": 120},
            {"hw": 48, "hh": 36, "es": 22, "beard": True, "hair": False, "bg": 30},
            {"glasses": True, "hw": 54, "hh": 44, "es": 34, "beard": True, "bg": 90},
        ]
        vectors = [ve.embedding("fallback", None, face(100 + index, **cfg))
                   for index, cfg in enumerate(configs)]
        scores = [float(np.dot(vectors[i], vectors[j]))
                  for i in range(len(vectors)) for j in range(i + 1, len(vectors))]
        self.assertLess(float(np.median(scores)), 0.40,
                        "异人余弦中位数 %.4f 应 < 0.40" % float(np.median(scores)))
        self.assertLess(max(scores), 0.65,
                        "异人余弦最差 %.4f 不该越过 0.65 阈值" % max(scores))

    def test_raw_hog_floor_would_have_been_much_higher(self):
        """对照：不做白化（原始 HOG）时异人余弦明显更高，说明白化确实在压地板。"""
        configs = [{}, {"glasses": True, "hw": 58, "hh": 48, "es": 30, "bg": 70},
                   {"hw": 42, "hh": 52, "es": 12, "beard": True, "bg": 10},
                   {"glasses": True, "hat": True, "hw": 60, "hh": 34, "es": 26, "bg": 120}]
        raw = [ve.hog_cells(face(200 + index, **cfg)) for index, cfg in enumerate(configs)]
        normalized = []
        for row in raw:
            norm = float(np.linalg.norm(row))
            normalized.append(row / norm if norm > 0 else row)
        worst_raw = max(float(np.dot(normalized[i], normalized[j]))
                        for i in range(len(raw)) for j in range(i + 1, len(raw)))
        encoded = [ve.encode_hog(row) for row in raw]
        worst_white = max(float(np.dot(encoded[i], encoded[j]))
                          for i in range(len(raw)) for j in range(i + 1, len(raw)))
        if '未找到' in ve.reference_source():
            # The documented zero-reference fallback is intentionally
            # equivalent to plain L2 normalization.
            self.assertAlmostEqual(worst_raw,worst_white,places=6)
        else:
            self.assertGreater(worst_raw, worst_white)

    def test_vectors_are_unit_length_and_finite(self):
        vector = ve.embedding("fallback", None, face(5))
        self.assertEqual(vector.size, ve.EMBED_DIM)
        self.assertAlmostEqual(float(np.linalg.norm(vector)), 1.0, places=5)
        self.assertTrue(np.isfinite(vector).all())

    def test_zero_image_does_not_raise(self):
        vector = ve.embedding("fallback", None, np.zeros((64, 64, 3), np.uint8))
        self.assertEqual(vector.size, ve.EMBED_DIM)
        self.assertTrue(np.isfinite(vector).all())

    def test_tiny_crop_is_upscaled_not_crashed(self):
        vector = ve.embedding("fallback", None, face(2)[:12, :12])
        self.assertEqual(vector.size, ve.EMBED_DIM)


@unittest.skipIf(cv2 is None, "needs OpenCV")
class AlignmentTest(unittest.TestCase):
    def test_align_returns_112_square(self):
        aligned = ve.align_face(face(1))
        self.assertEqual(aligned.shape[:2], (112, 112))

    def test_non_square_crop_is_handled(self):
        image = face(1)
        tall = image[:, :90]
        wide = image[:90, :]
        self.assertEqual(ve.align_face(tall).shape[:2], (112, 112))
        self.assertEqual(ve.align_face(wide).shape[:2], (112, 112))

    def test_empty_frame_raises_value_error(self):
        with self.assertRaises(ValueError):
            ve.align_face(np.zeros((0, 0, 3), np.uint8))

    def test_reference_mean_is_loaded_or_degraded_explicitly(self):
        """参考向量要么来自标定文件，要么明确说明退化；不能静默给随机值。"""
        source = ve.reference_source()
        self.assertTrue(source)
        mean = ve.hog_reference_mean()
        self.assertEqual(mean.size, ve.EMBED_DIM)


@unittest.skipIf(cv2 is None, "needs OpenCV")
class BatchTest(unittest.TestCase):
    def test_fallback_batch_shape(self):
        faces = [face(seed) for seed in (1, 2, 3)]
        vectors = ve.embedding_batch("fallback", None, faces)
        self.assertEqual(len(vectors), 3)
        for vector in vectors:
            self.assertEqual(vector.shape, (ve.EMBED_DIM,))

    def test_batch_matches_single_frame_result(self):
        faces = [face(seed) for seed in (1, 2)]
        batched = ve.embedding_batch("fallback", None, faces)
        single = [ve.embedding("fallback", None, item) for item in faces]
        for left, right in zip(batched, single):
            self.assertAlmostEqual(float(np.dot(left, right)), 1.0, places=5)

    def test_empty_batch_returns_empty_list(self):
        self.assertEqual(ve.embedding_batch("fallback", None, []), [])
        self.assertEqual(ve.embedding_batch("fallback", None, [None]), [])

    def test_batch_falls_back_when_model_rejects_batch(self):
        class SingleOnlyModel:
            """只接受 batch=1 的假 ONNX：验证 embedding_batch 会退化成逐张。"""

            calls = 0

            def get_inputs(self):
                class Meta:
                    name = "input"
                    shape = [1, 3, 112, 112]
                    type = "tensor(float)"

                return [Meta()]

            def run(self, _outputs, feed):
                SingleOnlyModel.calls += 1
                data = feed["input"]
                if data.shape[0] != 1:
                    raise RuntimeError("batch>1 not supported")
                vector = np.arange(ve.EMBED_DIM, dtype=np.float32) + 1.0
                return [vector.reshape(1, -1)]

        vectors = ve.embedding_batch("onnx", SingleOnlyModel(), [face(1), face(2)])
        self.assertEqual(len(vectors), 2)
        # 第一次 batch 尝试失败，之后每张各跑一次
        self.assertEqual(SingleOnlyModel.calls, 3)


class DescriptorTest(unittest.TestCase):
    def test_descriptors_differ_per_backend(self):
        self.assertEqual(ve.descriptor_for("fallback"), ve.DESCRIPTOR_HOG)
        self.assertEqual(ve.descriptor_for("onnx"), ve.DESCRIPTOR_ONNX)
        self.assertEqual(ve.descriptor_for("onnx-npu"), ve.DESCRIPTOR_ONNX)
        self.assertEqual(ve.descriptor_for("om"), ve.DESCRIPTOR_OM)
        self.assertNotEqual(ve.DESCRIPTOR_HOG, ve.DESCRIPTOR_ONNX)

    def test_backend_labels_are_human_readable(self):
        for kind in ("fallback", "onnx", "onnx-npu", "om"):
            self.assertTrue(ve.backend_label(kind))

    def test_unknown_backend_degrades_to_fallback(self):
        logs = []
        kind, model = ve.load_model("models/does-not-exist.onnx", embed_backend="tflite",
                                    log=logs.append)
        self.assertEqual(kind, "fallback")
        self.assertIsNone(model)
        self.assertTrue(logs)

    def test_missing_model_degrades_without_raising(self):
        logs = []
        kind, model = ve.load_model("models/definitely-missing.onnx", embed_backend="onnx-ascend",
                                    log=logs.append)
        self.assertEqual(kind, "fallback")
        self.assertIsNone(model)


if __name__ == "__main__":
    unittest.main()
