"""识别历史：认出住户要落库、同一人 30s 内不重复刷屏、未识别的不记录。"""
import unittest

import numpy as np

from app.services.vision import FaceEntry, VisionService
from core.config import VisionConfig


class EventSinkTest(unittest.TestCase):
    def setUp(self):
        self.cfg = VisionConfig(dedupe_seconds=8.0, max_faces=3)
        self.service = VisionService(self.cfg, ".", on_state=lambda message: None)
        self.events = []
        self.service.set_event_sink(self.events.append)
        self.frame = np.zeros((480, 640, 3), dtype=np.uint8)

    def owner(self, score=0.66):
        return FaceEntry(box=(100, 100, 120, 120), score=score, name="张三", owner_id="u1",
                         is_owner=True, recognized=True)

    def stranger(self):
        return FaceEntry(box=(300, 100, 100, 100), score=0.2, recognized=True)

    def test_owner_event_written_once_per_window(self):
        self.service._record_events(self.frame, [self.owner()], 100.0)
        self.service._record_events(self.frame, [self.owner()], 110.0)
        self.assertEqual(len(self.events), 1, "30 秒内同一住户只记一条")
        self.service._record_events(self.frame, [self.owner(0.7)], 131.0)
        self.assertEqual(len(self.events), 2, "超过窗口后再记一条")

    def test_event_carries_score_and_frame(self):
        self.service._record_events(self.frame, [self.owner(0.77)], 100.0)
        event = self.events[0]
        self.assertEqual(event["kind"], "owner")
        self.assertEqual(event["owner_id"], "u1")
        self.assertAlmostEqual(event["score"], 0.77, places=3)
        self.assertIs(event["frame"], self.frame, "要带上原帧，供落库时存采集照")

    def test_stranger_event_is_deduped(self):
        self.service._record_events(self.frame, [self.stranger()], 100.0)
        self.service._record_events(self.frame, [self.stranger()], 103.0)
        self.assertEqual(len(self.events), 1)
        self.assertEqual(self.events[0]["kind"], "unrecognized")

    def test_unrecognized_entries_are_skipped(self):
        entry = FaceEntry(box=(10, 10, 50, 50), recognized=False)
        self.service._record_events(self.frame, [entry], 100.0)
        self.assertEqual(self.events, [])

    def test_no_sink_does_not_crash(self):
        service = VisionService(self.cfg, ".", on_state=lambda message: None)
        service._record_events(self.frame, [self.owner()], 100.0)


if __name__ == "__main__":
    unittest.main()
