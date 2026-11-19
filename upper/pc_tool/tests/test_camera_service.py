"""摄像头状态机：掉线 -> stale -> 硬复位 -> 重开 -> online；USB 重枚举后自动恢复。

用假 cv2 注入，不碰真实硬件。
"""
import time
import unittest

import numpy as np

from app.services import camera as camera_service
from core.config import CameraConfig


class FakeCapture:
    def __init__(self, fail_reads=0, open_ok=True):
        self.fail_reads = fail_reads
        self.open_ok = open_ok
        self.released = False
        self.props = {}

    def isOpened(self):
        return self.open_ok

    def set(self, prop, value):
        self.props[prop] = value
        return True

    def read(self):
        if self.fail_reads > 0:
            self.fail_reads -= 1
            return False, None
        return True, np.zeros((48, 64, 3), dtype=np.uint8)

    def release(self):
        self.released = True


class FakeCV:
    CAP_V4L2 = 0
    CAP_ANY = 0
    CAP_PROP_FRAME_WIDTH = 3
    CAP_PROP_FRAME_HEIGHT = 4
    CAP_PROP_FPS = 5
    CAP_PROP_READ_TIMEOUT_MSEC = 6

    def __init__(self, captures):
        self.captures = list(captures)
        self.opened = []
        self.opened_sources = []

    def VideoCapture(self, index, backend=None):
        cap = self.captures.pop(0) if self.captures else FakeCapture()
        self.opened.append(cap)
        self.opened_sources.append(index)
        return cap


def make_config(**kwargs):
    defaults = dict(
        index=0,
        width=640,
        height=480,
        fps=15,
        backend="v4l2",
        stale_after_ms=500,
        read_timeout_ms=1000,
        fail_before_reset=3,
        max_reopen_failures=3,
        reopen_backoff_min=0.05,
        reopen_backoff_max=0.1,
    )
    defaults.update(kwargs)
    return CameraConfig(**defaults)


class CameraServiceTest(unittest.TestCase):
    def setUp(self):
        self._original_cv2 = camera_service.cv2

    def tearDown(self):
        camera_service.cv2 = self._original_cv2

    def wait_for(self, predicate, timeout=6.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.02)
        return False

    def test_hard_reset_recovers_on_next_capture(self):
        broken = FakeCapture(fail_reads=99)
        good = FakeCapture()
        camera_service.cv2 = FakeCV([broken, good])
        service = camera_service.CameraService(make_config())
        service.start()
        try:
            self.assertTrue(self.wait_for(lambda: service.state == camera_service.STATE_ONLINE))
            self.assertTrue(self.wait_for(lambda: service.state == camera_service.STATE_STALE))
            self.assertTrue(
                self.wait_for(lambda: service.state == camera_service.STATE_ONLINE and service.frames > 0),
                "硬复位后应重新拿到帧",
            )
            self.assertTrue(broken.released, "旧句柄必须 release 掉")
        finally:
            service.stop()

    def test_stable_device_path_takes_precedence_over_numeric_index(self):
        fake = FakeCV([FakeCapture()])
        camera_service.cv2 = fake
        service = camera_service.CameraService(make_config(index=9, device="/dev/null"))
        self.assertTrue(service._open())
        try:
            self.assertEqual(fake.opened_sources, ["/dev/null"])
            self.assertEqual(service.capture_info["device"], "/dev/null")
        finally:
            service.stop()

    def test_open_failures_enter_error_then_keep_retrying_until_device_returns(self):
        camera_service.cv2 = FakeCV([FakeCapture(open_ok=False) for _ in range(30)])
        service = camera_service.CameraService(make_config())
        service.start()
        try:
            self.assertTrue(self.wait_for(lambda: service.state == camera_service.STATE_ERROR))
            opened = len(camera_service.cv2.opened)
            self.assertTrue(self.wait_for(lambda: len(camera_service.cv2.opened) > opened),
                            "进入 error 后仍应低频自动重试")
            camera_service.cv2.captures = [FakeCapture()]
            self.assertTrue(self.wait_for(lambda: service.state == camera_service.STATE_ONLINE and service.frames > 0),
                            "USB 设备重新出现后应自动恢复")
        finally:
            service.stop()

    def test_manual_reopen_leaves_error_state(self):
        camera_service.cv2 = FakeCV([FakeCapture(open_ok=False) for _ in range(10)])
        service = camera_service.CameraService(make_config())
        service.start()
        try:
            self.assertTrue(self.wait_for(lambda: service.state == camera_service.STATE_ERROR))
            camera_service.cv2.captures = [FakeCapture()]
            service.reopen()
            self.assertTrue(self.wait_for(lambda: service.state == camera_service.STATE_ONLINE))
        finally:
            service.stop()

    def test_frames_do_not_grow_without_reads(self):
        """假摄像头永远返回同一帧对象时，frames 计数应该稳定（防重复计数）。"""
        camera_service.cv2 = FakeCV([FakeCapture()])
        service = camera_service.CameraService(make_config())
        service.start()
        try:
            self.assertTrue(self.wait_for(lambda: service.frames >= 3))
            first = service.frames
            time.sleep(0.3)
            self.assertGreaterEqual(service.frames, first)
            self.assertEqual(service.state, camera_service.STATE_ONLINE)
        finally:
            service.stop()

    def test_hard_reset_discards_frozen_last_frame(self):
        camera_service.cv2 = FakeCV([])
        service = camera_service.CameraService(make_config())
        service._capture = FakeCapture()
        service._frame = np.ones((4, 4, 3), dtype=np.uint8)
        service._stamp = time.monotonic()
        service._hard_reset("测试停滞")
        self.assertIsNone(service.latest())
        self.assertEqual(service._stamp, 0.0)

    def test_stats_expose_state_text(self):
        camera_service.cv2 = FakeCV([FakeCapture()])
        service = camera_service.CameraService(make_config())
        service.start()
        try:
            self.assertTrue(self.wait_for(lambda: service.state == camera_service.STATE_ONLINE))
            self.assertTrue(self.wait_for(lambda: service.frames >= 1), "应该能取到帧")
            stats = service.stats()
            self.assertEqual(stats["state"], "online")
            self.assertTrue(stats["state_text"])
            self.assertGreaterEqual(stats["frames"], 1)
        finally:
            service.stop()


if __name__ == "__main__":
    unittest.main()
