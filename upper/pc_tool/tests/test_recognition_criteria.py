"""识别判据（P0）：阈值抬起、相对间隔、一对一分配、陌生人归并。

这些用例全部绕开 Haar/模型：直接构造 FaceEntry + 假特征，验证
"两个人不会被识别成同一个对象"这条最关键的修复。
"""
import unittest

import numpy as np

from app.services.strangers import PendingClusters, cluster_existing, position_key
from app.services.vision import FaceEntry, VisionService, _second_best
from core.config import Config, ConfigError, VisionConfig


class FakeDetection:
    def __init__(self, box, vector):
        self.box = box
        self.face = np.zeros((4, 4, 3), dtype=np.uint8)  # 只是占位，特征由 batch 替身给
        self.body = self.face
        self.quality = 0.8


def unit(vector):
    data = np.asarray(vector, dtype=np.float32)
    return data / np.linalg.norm(data)


A = unit([1.0, 0.0, 0.0, 0.0])
B = unit([0.0, 1.0, 0.0, 0.0])
# 与 A 余弦 0.70 的"另一个人的脸"：专门用来制造"两张脸都像同一个住户"
A_LIKE = unit([0.70, np.sqrt(1 - 0.49), 0.0, 0.0])


class AttachIdentitiesTest(unittest.TestCase):
    def build(self, owners, threshold=0.65, margin=0.06):
        cfg = VisionConfig(fallback_threshold=threshold, match_margin=margin,
                           recognition_period_ms=0)
        service = VisionService(cfg, ".", on_state=lambda message: None)
        service.ready = True
        service.model_kind = "fallback"
        service.model = None
        self.vectors = {}

        def fake_batch(kind, model, faces):
            return [self.vectors[id(face)] for face in faces]

        service._embed_batch = fake_batch
        service._owner_source = lambda: owners
        self.service = service
        return service

    def attach(self, pairs):
        """pairs: [(entry, vector)] -> 调 _attach_identities（batch 用注入替身）。"""
        entries = [entry for entry, _ in pairs]
        detections = []
        for entry, vector in pairs:
            detection = FakeDetection(entry.box, vector)
            self.vectors[id(detection.face)] = vector
            detections.append(detection)
        self.service._attach_identities(entries, detections, now=1e9)
        return entries

    def test_fallback_threshold_is_used_for_hog(self):
        """降级特征用 fallback_threshold(0.65)，不是 match_threshold(0.45)。"""
        owners = [("o1", "张三", A, "hog64x8-v3")]
        self.build(owners)
        entry = FaceEntry((0, 0, 50, 50))
        self.attach([(entry, A)])
        self.assertTrue(entry.is_owner)
        self.assertEqual(entry.owner_id, "o1")

        # 余弦 0.55 的人：高于 0.45（旧 ONNX 阈值）但低于 0.65 → 必须认不出
        weak = unit([0.55, np.sqrt(1 - 0.3025), 0.0, 0.0])
        self.build(owners)
        entry = FaceEntry((0, 0, 50, 50))
        self.attach([(entry, weak)])
        self.assertFalse(entry.is_owner, "0.55 不该命中 0.65 阈值的降级特征")
        self.assertTrue(entry.recognized, "仍要标记为'识别过'，界面画橙色框")

    def test_relative_margin_rejects_close_call(self):
        """第一名与第二名只差 0.01 < margin=0.06 → 认不出胜过认错。"""
        second = unit([0.90, np.sqrt(1 - 0.81), 0.0, 0.0])
        first = unit([0.91, np.sqrt(1 - 0.8281), 0.0, 0.0])
        owners = [("o1", "甲", first, "hog64x8-v3"), ("o2", "乙", second, "hog64x8-v3")]
        self.build(owners, margin=0.06)
        entry = FaceEntry((0, 0, 50, 50))
        query = unit([1.0, 0.0, 0.0, 0.0])
        self.attach([(entry, query)])
        self.assertFalse(entry.is_owner, "分差 0.01 太接近，必须放弃")

        # 同一组住户，把间隔降到 0.005 就应该认了
        self.build(owners, margin=0.005)
        entry = FaceEntry((0, 0, 50, 50))
        self.attach([(entry, query)])
        self.assertTrue(entry.is_owner)

    def test_two_faces_never_share_one_owner(self):
        """两个人都有 0.70 以上的分：只能有一个拿到住户，另一个必须是陌生人。"""
        owners = [("o1", "张三", A, "hog64x8-v3")]
        self.build(owners, threshold=0.65, margin=0.0)
        left = FaceEntry((0, 0, 50, 50))
        right = FaceEntry((200, 0, 50, 50))
        left_query = unit([1.0, 0.0, 0.0, 0.0])       # 余弦 1.00
        right_query = A_LIKE                           # 余弦 0.70
        self.attach([(left, left_query), (right, right_query)])
        owners_hit = [entry for entry in (left, right) if entry.is_owner]
        self.assertEqual(len(owners_hit), 1, "一个住户只能被一张脸认领")
        self.assertEqual(owners_hit[0].owner_id, "o1")
        other = right if owners_hit[0] is left else left
        self.assertFalse(other.is_owner)
        self.assertTrue(other.recognized)

    def test_old_descriptor_is_skipped(self):
        """旧算法特征不参与比对，并只提示一次（否则每次识别都刷日志）。"""
        owners = [("o1", "旧住户", A, "pixel32x16-v1")]
        service = self.build(owners)
        messages = []
        service._on_state = messages.append
        entry = FaceEntry((0, 0, 50, 50))
        self.attach([(entry, A)])
        self.assertFalse(entry.is_owner)
        self.assertTrue(any("旧算法" in (message or "") for message in messages))

    def test_score_is_clamped_to_unit_interval(self):
        owners = [("o1", "张三", A, "hog64x8-v3")]
        self.build(owners)
        entry = FaceEntry((0, 0, 50, 50))
        self.attach([(entry, unit([1.0, 0.0, 0.0, 0.0]))])
        self.assertGreaterEqual(entry.score, 0.0)
        self.assertLessEqual(entry.score, 1.0)


class SecondBestTest(unittest.TestCase):
    def test_second_best_ignores_excluded_column(self):
        row = [0.9, 0.3, 0.5]
        self.assertAlmostEqual(_second_best(row, 0), 0.5)
        self.assertAlmostEqual(_second_best(row), 0.9)
        self.assertAlmostEqual(_second_best([]), 0.0)
        # 只有一列且被排除 → 没有第二名
        self.assertAlmostEqual(_second_best([0.4], 0), 0.0)


class ConfigGuardTest(unittest.TestCase):
    def test_margin_range_is_validated(self):
        with self.assertRaises(ConfigError):
            VisionConfig(match_margin=0.5).validate()
        with self.assertRaises(ConfigError):
            VisionConfig(fallback_threshold=0.0).validate()
        VisionConfig(match_margin=0.06, fallback_threshold=0.65).validate()

    def test_stranger_and_profile_ranges(self):
        with self.assertRaises(ConfigError):
            VisionConfig(stranger_threshold=0.0).validate()
        with self.assertRaises(ConfigError):
            VisionConfig(profile_min_neighbors=9).validate()
        with self.assertRaises(ConfigError):
            VisionConfig(profile_width=16).validate()
        with self.assertRaises(ConfigError):
            VisionConfig(nms_threshold=0.95).validate()
        with self.assertRaises(ConfigError):
            VisionConfig(embed_backend="tflite").validate()

    def test_serial_default_is_by_id_symlink(self):
        """默认串口必须是 by-id 软链（CH343 是 ttyACM，写 ttyUSB0 永远打不开）。"""
        cfg = Config()
        self.assertIn("/dev/serial/by-id/", cfg.serial.gimbal_port)
        self.assertTrue(cfg.serial.gimbal_auto_scan)

    def test_tts_and_llm_ranges(self):
        with self.assertRaises(ConfigError):
            Config.from_dict({"tts": {"volume": 400}})
        with self.assertRaises(ConfigError):
            Config.from_dict({"tts": {"engine": "festival"}})
        with self.assertRaises(ConfigError):
            Config.from_dict({"llm": {"timeout": 1.0}})
        with self.assertRaises(ConfigError):
            Config.from_dict({"llm": {"max_tokens": 8}})


class StrangerClusteringTest(unittest.TestCase):
    def records(self):
        return [
            {"stranger_id": "S1", "embedding": A, "embedding_ok": True,
             "descriptor": "hog64x8-v3"},
            {"stranger_id": "S2", "embedding": B, "embedding_ok": True,
             "descriptor": "hog64x8-v3"},
        ]

    def test_same_person_maps_to_existing_archive(self):
        stranger_id, score = cluster_existing(A, self.records(), 0.60, "hog64x8-v3")
        self.assertEqual(stranger_id, "S1")
        self.assertAlmostEqual(score, 1.0, places=5)

    def test_different_person_does_not_match(self):
        other = unit([0.0, 0.0, 1.0, 0.0])
        stranger_id, _ = cluster_existing(other, self.records(), 0.60, "hog64x8-v3")
        self.assertIsNone(stranger_id, "正交特征不该归并到任何已有档案")

    def test_descriptor_mismatch_is_ignored(self):
        records = [{"stranger_id": "S1", "embedding": A, "embedding_ok": True,
                    "descriptor": "w600k-r50-v1"}]
        stranger_id, _ = cluster_existing(A, records, 0.60, "hog64x8-v3")
        self.assertIsNone(stranger_id, "跨算法版本的特征不能互相归并")

    def test_corrupt_archive_is_skipped(self):
        records = [{"stranger_id": "S1", "embedding": A, "embedding_ok": False,
                    "descriptor": "hog64x8-v3"}]
        stranger_id, _ = cluster_existing(A, records, 0.60, "hog64x8-v3")
        self.assertIsNone(stranger_id)

    def test_none_vector_is_safe(self):
        self.assertIsNone(cluster_existing(None, self.records())[0])
        self.assertIsNone(cluster_existing(np.zeros(4), self.records())[0])

    def test_position_key_buckets_by_center(self):
        self.assertEqual(position_key((0, 0, 40, 40)), position_key((10, 10, 40, 40)))
        self.assertNotEqual(position_key((0, 0, 40, 40)), position_key((400, 0, 40, 40)))


class PendingClustersTest(unittest.TestCase):
    def test_needs_confirm_frames_before_creating_archive(self):
        pending = PendingClusters(confirm_frames=3, merge_threshold=0.6)
        key = (0, 0)
        self.assertIsNone(pending.feed(key, A, now=1.0))
        self.assertIsNone(pending.feed(key, A, now=1.1))
        confirmed = pending.feed(key, A, now=1.2)
        self.assertIsNotNone(confirmed)
        self.assertAlmostEqual(float(np.linalg.norm(confirmed)), 1.0, places=5)

    def test_person_change_resets_counter(self):
        pending = PendingClusters(confirm_frames=3, merge_threshold=0.6)
        key = (0, 0)
        pending.feed(key, A, now=1.0)
        pending.feed(key, A, now=1.1)
        self.assertIsNone(pending.feed(key, B, now=1.2), "同格换人必须重新计数")
        self.assertIsNone(pending.feed(key, B, now=1.3))
        self.assertIsNotNone(pending.feed(key, B, now=1.4))

    def test_expired_pending_is_dropped(self):
        pending = PendingClusters(confirm_frames=2, ttl=1.0)
        pending.feed((0, 0), A, now=0.0)
        self.assertIsNone(pending.feed((0, 0), A, now=5.0))
        self.assertEqual(pending.pending_count(), 1)

    def test_empty_vector_is_ignored(self):
        pending = PendingClusters(confirm_frames=1)
        self.assertIsNone(pending.feed((0, 0), None, now=0.0))
        self.assertIsNone(pending.feed((0, 0), np.zeros(4), now=0.0))


if __name__ == "__main__":
    unittest.main()


class StrangerEventFlowTest(unittest.TestCase):
    """识别线程的陌生人归并：单帧不建档，连续稳定帧建档，再来只累加不复建。"""

    def build(self):
        import tempfile
        from pathlib import Path
        import types

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = VisionConfig(recognition_period_ms=0, stranger_cluster_frames=2,
                           stranger_threshold=0.60, dedupe_seconds=2.0)
        service = VisionService(cfg, Path(tmp.name), on_state=lambda message: None)
        service.ready = True
        service.model_kind = "fallback"
        service.model = None
        service.descriptor = "hog64x8-v3"
        rng = np.random.RandomState(7)
        vector = rng.rand(512).astype(np.float32)
        vector /= np.linalg.norm(vector)
        self.vector = vector
        service._owner_source = lambda: [("o1", "住户", -vector, "hog64x8-v3")]
        service._embed_batch = lambda kind, model, faces: [vector.copy() for _ in faces]
        self.events = []
        service.set_event_sink(self.events.append)
        service.set_stranger_source(lambda: [])
        self.service = service
        self._types = types
        return service

    def step(self, now, box=(100, 100, 60, 60)):
        det = self._types.SimpleNamespace(
            box=box, face=np.zeros((4, 4, 3), np.uint8), quality=0.8
        )
        entry = FaceEntry(box)
        self.service._attach_identities([entry], [det], now=now)
        self.service._record_events(np.zeros((480, 640, 3), np.uint8), [entry], now=now)
        return entry

    def test_single_frame_does_not_create_archive(self):
        self.build()
        self.step(1000.0)
        self.assertEqual(self.service._local_strangers, [])
        # 单帧仍会记一条 kind='unrecognized'（谁都说不上是谁），但绝不建陌生人档案
        self.assertEqual([e["kind"] for e in self.events], ["unrecognized"])
        self.assertIsNone(self.events[0]["stranger_id"])

    def test_stable_frames_create_one_archive(self):
        self.build()
        self.step(1000.0)
        self.step(1000.1)
        self.assertEqual(len(self.service._local_strangers), 1)
        stranger_events = [e for e in self.events if e["kind"] == "stranger"]
        self.assertEqual(len(stranger_events), 1)
        self.assertTrue(stranger_events[0]["new"])
        self.assertTrue(stranger_events[0]["stranger_id"])

    def test_revisit_reuses_same_stranger(self):
        self.build()
        self.step(1000.0)
        self.step(1000.1)
        stranger_id = self.service._local_strangers[0]["stranger_id"]
        # 过了 dedupe 间隔再来一次：应命中已有档案，不新建
        self.step(1100.0)
        self.assertEqual(len(self.service._local_strangers), 1)
        last = [e for e in self.events if e["kind"] == "stranger"][-1]
        self.assertEqual(last["stranger_id"], stranger_id)
        self.assertFalse(last["new"])

    def test_owner_is_never_treated_as_stranger(self):
        self.build()
        service = self.service
        # 让住户命中：特征与住户一致（正向量）
        service._owner_source = lambda: [("o1", "住户", self.vector, "hog64x8-v3")]
        entry = self.step(1000.0)
        self.assertTrue(entry.is_owner)
        self.assertEqual([e for e in self.events if e["kind"] == "stranger"], [])
        owner_events = [e for e in self.events if e["kind"] == "owner"]
        self.assertEqual(len(owner_events), 1)
