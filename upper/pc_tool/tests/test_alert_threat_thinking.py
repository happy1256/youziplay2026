"""Unit tests for alert-audio cache invalidation, threat arbitration and thinking prompt."""
from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace

from app.services.alert_audio import AlertAudioCache
from app.services.control import ControlService
from app.services.local_dialog import ConversationService


class TestAlertAudioCache(unittest.TestCase):
    def _cache(self, length_scale: float = 1.25):
        root = Path(tempfile.mkdtemp())
        cache = AlertAudioCache(root=root, endpoint="http://127.0.0.1:9",
                                length_scale=length_scale, volume=0.6, engine="piper")
        calls = []

        def fake_synth(text):
            calls.append(text)
            return b"RIFF" + b"\0" * 2000

        cache._synth = fake_synth
        return cache, calls

    def test_reuse_then_invalidate_on_speed_change(self):
        cache, calls = self._cache(1.25)
        text = "test warning"
        path = cache.ensure(43, text)
        self.assertIsNotNone(path)
        self.assertTrue(Path(path).is_file())
        self.assertEqual(len(calls), 1)

        # Same synth params -> reuse cached WAV, no re-synth.
        cache.ensure(43, text)
        self.assertEqual(len(calls), 1)

        # Changing length_scale must invalidate the cache key.
        cache.length_scale = 2.5
        cache.ensure(43, text)
        self.assertEqual(len(calls), 2)

    def test_text_change_invalidates(self):
        cache, calls = self._cache(1.25)
        cache.ensure(1, "one")
        cache.ensure(1, "two")
        self.assertEqual(len(calls), 2)


class _FakeLink:
    def __init__(self):
        self.calls = []

    def set_visual_error(self, *args, **kwargs):
        self.calls.append((args, kwargs))


def _service(pan_sign: float = 1.0, tilt_sign: float = -1.0) -> ControlService:
    svc = object.__new__(ControlService)
    svc._threat_lock = threading.Lock()
    svc._threat = None
    svc._threat_timeout = 0.6
    svc.config = SimpleNamespace(gimbal=SimpleNamespace(
        target_x=0.5, target_y=0.5, pan_sign=pan_sign, tilt_sign=tilt_sign))
    svc._tracking_info = {}
    return svc


class TestThreatArbitration(unittest.TestCase):
    def test_fresh_and_timeout(self):
        svc = _service()
        self.assertIsNone(svc._fresh_threat())
        svc.set_threat_target(100, 50, 1)
        self.assertIsNotNone(svc._fresh_threat())
        svc._threat_timeout = -1.0
        self.assertIsNone(svc._fresh_threat())
        svc.clear_threat()
        self.assertIsNone(svc._fresh_threat())

    def test_publish_centered_gives_zero_error(self):
        svc = _service(pan_sign=1.0, tilt_sign=-1.0)
        svc.set_threat_target(320, 240, 1)  # center of 640x480
        link = _FakeLink()
        ok = svc._publish_threat(link, svc._fresh_threat(), (480, 640))
        self.assertFalse(ok)
        self.assertEqual(link.calls, [])

    def test_publish_offset_respects_tilt_sign(self):
        svc = _service(pan_sign=1.0, tilt_sign=-1.0)
        svc.set_threat_target(160, 120, 1)  # left-top quadrant in 640x480
        link = _FakeLink()
        svc._publish_threat(link, svc._fresh_threat(), (480, 640))
        self.assertEqual(link.calls, [])
        # Flipping tilt_sign must flip the vertical error sign.
        svc2 = _service(pan_sign=1.0, tilt_sign=1.0)
        svc2.set_threat_target(160, 120, 1)
        link2 = _FakeLink()
        svc2._publish_threat(link2, svc2._fresh_threat(), (480, 640))
        self.assertEqual(link2.calls, [])


class _FakeTTS:
    def __init__(self, file_ok: bool):
        self.file_ok = file_ok
        self.files = []
        self.texts = []

    def enqueue_file(self, path):
        self.files.append(path)
        return self.file_ok

    def enqueue(self, text):
        self.texts.append(text)


class TestThinkingPrompt(unittest.TestCase):
    def _service(self, file_ok: bool):
        svc = object.__new__(ConversationService)
        tts = _FakeTTS(file_ok)
        svc.app = SimpleNamespace(
            config=SimpleNamespace(root_dir=lambda: Path("/tmp"),
                                   tts=SimpleNamespace(thinking_audio_path="models/x.wav")),
            tts=tts,
        )
        return svc, tts

    def test_plays_cached_file(self):
        svc, tts = self._service(True)
        svc._thinking_prompt()
        self.assertEqual(len(tts.files), 1)
        self.assertEqual(tts.texts, [])

    def test_falls_back_to_text(self):
        svc, tts = self._service(False)
        svc._thinking_prompt()
        self.assertEqual(len(tts.files), 1)
        self.assertEqual(len(tts.texts), 1)


if __name__ == "__main__":
    unittest.main()
