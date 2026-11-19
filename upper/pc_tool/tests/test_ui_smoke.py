"""UI 冒烟：六个页面都能构造、能刷新、能切页，且不需要摄像头/串口。

没有可用 DISPLAY 时自动跳过（CI / headless 环境不误报）。
"""
import os
import unittest


def _display_available() -> bool:
    if not os.environ.get("DISPLAY"):
        return False
    try:
        import tkinter

        root = tkinter.Tk()
        root.destroy()
        return True
    except Exception:
        return False


HAS_DISPLAY = _display_available()


@unittest.skipUnless(HAS_DISPLAY, "需要可用的 DISPLAY")
class PageSmokeTest(unittest.TestCase):
    def build_app(self):
        """最小化 GuardApp：只装配页面依赖的属性，不启动摄像头/串口线程。"""
        import tempfile
        from pathlib import Path

        import tkinter as tk

        from app.services.control import ControlService
        from app.services.data import DataFacade
        from core.config import Config

        class StubApp:
            pass

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        config = Config()
        config.storage.output_dir = tmp.name
        config.storage.log_dir = tmp.name
        config.serial.gimbal_enabled = False
        config.camera.index = 99

        app = StubApp()
        app.config = config
        app.root = tk.Tk()
        self.addCleanup(app.root.destroy)
        app._errors = 0
        app.data = DataFacade(config, on_error=lambda message: None)
        app.control = ControlService(config, on_log=lambda message: None,
                                     on_error=lambda message: None)
        app.log = lambda message: None
        app.report_exception = lambda message: None
        app.post = lambda fn: fn()
        app.apply_config = lambda: None
        app.audio_level = lambda: {"dbfs": -90.0, "speaking": False}
        app.audio = type("A", (), {"devices": lambda self: [], "device": "",
                                   "last_error": "", "start": lambda self: False,
                                   "stop": lambda self: None})()
        app.start_audio = lambda: False
        app.stop_audio = lambda: None
        app.vision = type("V", (), {
            "status": lambda self: {
                "ready": True, "model_kind": "fallback", "backend_text": "CPU 降级",
                "descriptor": "hog64x8-v3", "threshold": 0.65, "detect_fps": 0.0,
                "detect_ms": 0.0, "analyzed_frames": 0, "analyzer": False,
                "npu_available": True, "npu_used": False, "npu_message": "", "error": "",
                "detector_error": "", "embed_backend": "fallback", "embed_ms": 0.0,
                "faces": 0,
            },
            "latest_detections": lambda self, max_age_ms=None: ([], 999, True),
            "summary": lambda self: "特征 CPU 降级｜阈值 0.65",
        })()
        app.camera = type("C", (), {
            "stats": lambda self: {"state": "error", "state_text": "掉线", "frames": 0,
                                   "fps": 0.0, "errors": 0, "reopens": 0, "last_error": ""},
            "latest_with_age": lambda self: (None, 999.0),
            "age": lambda self: 999.0,
        })()
        app.llm = type("L", (), {"describe": lambda self: "未发现本地模型",
                                 "probe": lambda self, force=False: ""})()
        app.tts = type("T", (), {"status": lambda self: "espeak-ng / cmn / 120%",
                                 "say": lambda self, text: True,
                                 "say_all": lambda self, segs: len(segs),
                                 "stop": lambda self: None,
                                 "self_test": lambda: {"ok": True, "engine": "espeak-ng",
                                                       "requested": "espeak-ng", "voice": "cmn",
                                                       "alsa_device": "", "spoken": 0,
                                                       "failures": 0, "last_error": ""}})()
        return app

    def test_all_pages_construct_and_refresh(self):
        from app.ui import PAGE_CLASSES

        app = self.build_app()
        for page_cls in PAGE_CLASSES:
            page = page_cls(app.root, app)
            try:
                if hasattr(page, "on_show"):
                    page.on_show()
                if hasattr(page, "refresh"):
                    page.refresh()
                if hasattr(page, "refresh_status"):
                    page.refresh_status()
                page.update_idletasks()
            finally:
                if hasattr(page, "on_hide"):
                    page.on_hide()
                page.destroy()

    def test_gimbal_observation_and_stale_values(self):
        from app.ui.gimbal import GimbalPage
        from core.protocol import c30d
        from tests.test_servo_observation import observation
        app=self.build_app()
        state=app.control.snapshot()
        state['gimbal']={'state':'online','port':'SIM','dry_run':False,'healthy':True,
                        'handshake_state':'ok','actual_pan':3.96,'actual_tilt':-1.98,
                        'battery_mv':12000,'stats':{'tx_frames':5,'rx_frames':8},
                        'firmware_version':'1.9','protocol_version':'2','error':'',
                        'observation':c30d.UplinkAssembler().feed(observation())[0].as_dict(),
                        'observation_age':.1,'observation_fresh':True}
        app.control.snapshot=lambda:state
        page=GimbalPage(app.root,app)
        try:
            page.refresh()
            self.assertEqual(page.axis_labels[0]['pwm'].cget('text'),'1544')
            self.assertEqual(page.axis_labels[1]['estimate'].cget('text'),'88.02')
            state['gimbal']['observation_fresh']=False
            page.refresh()
            self.assertEqual(page.axis_labels[0]['pwm'].cget('text'),'--')
        finally:
            page.destroy()


if __name__ == "__main__":
    unittest.main()
