"""Scheduling regressions; no camera, microphone, speaker or servo is opened."""
import json
import queue
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np

from app.main import GuardApp
from app.services.vision import VisionService
from app.ui.home import HomePage
from core.config import Config
from core.scheduling import LatestJsonMirror


class SchedulingTest(unittest.TestCase):
    def test_preview_rate_adapts_to_tk_lag_without_exceeding_requested_rate(self):
        page=HomePage.__new__(HomePage)
        page.renderer=SimpleNamespace(last_cost_ms=0.)
        page.app=SimpleNamespace(config=SimpleNamespace(ui=SimpleNamespace(preview_fps=20.)),_lag_ms=0.)
        self.assertEqual(page.tick_interval(),50)
        page.app._lag_ms=45.;self.assertGreaterEqual(page.tick_interval(),66)
        page.app._lag_ms=90.;self.assertGreaterEqual(page.tick_interval(),83)

    def test_tk_callback_drain_has_a_time_and_count_budget(self):
        app=GuardApp.__new__(GuardApp);app._queue=queue.Queue();app._closing=False
        app._queue_tick_id=None;app.root=SimpleNamespace(after=Mock(return_value='next'))
        app.report_exception=Mock()
        for _ in range(100):app._queue.put(lambda:time.sleep(.001))
        app._drain_ui_queue(schedule=True)
        self.assertFalse(app._queue.empty());app.root.after.assert_called_once()

    def test_startup_waits_for_camera_before_loading_vision(self):
        app=GuardApp.__new__(GuardApp);app._closing=False;app._startup_phase='wait-camera'
        app._startup_stage_at=time.monotonic()-3;app._vision_load_started=False
        app.camera=SimpleNamespace(latest_with_age=lambda:(None,float('inf')))
        started=[]
        app.vision=SimpleNamespace(ready=False,analyzer_running=False,analyzed_frames=0,
            start=lambda:started.append('vision'),start_analyzer=lambda *a:started.append('analyzer'))
        app.root=SimpleNamespace(after=Mock());app.log=lambda message:None
        app._startup_tick()
        self.assertEqual(started,['vision']);self.assertEqual(app._startup_phase,'wait-vision')

    def test_identity_backpressure_keeps_only_latest_exposure(self):
        cfg=Config();service=VisionService(cfg.vision,Path('.'))
        first=np.zeros((8,8,3),np.uint8);second=np.ones((8,8,3),np.uint8)
        service._offer_identity(first,[],[],1.,1.)
        service._offer_identity(second,[],[],2.,2.)
        self.assertEqual(service.identity_dropped,1)
        with service._identity_lock:pending=service._identity_pending
        self.assertIs(pending[0],second)

    def test_performance_mirror_is_background_and_latest_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'perf.json';mirror=LatestJsonMirror(path)
            self.addCleanup(mirror.close)
            mirror.publish({'seq':1});mirror.publish({'seq':2})
            deadline=time.monotonic()+2
            while time.monotonic()<deadline and not path.exists():time.sleep(.01)
            self.assertTrue(path.exists())
            self.assertEqual(json.loads(path.read_text(encoding='utf-8'))['seq'],2)


if __name__=='__main__':unittest.main()
