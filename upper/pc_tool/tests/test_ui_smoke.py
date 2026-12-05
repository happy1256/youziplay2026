"""UI 冒烟：六个页面都能构造、能刷新、能切页，且不需要摄像头/串口。

没有可用 DISPLAY 时自动跳过（CI / headless 环境不误报）。
"""
import os
import unittest
import gc
import threading


def _display_available() -> bool:
    if not os.environ.get("DISPLAY"):
        return False
    try:
        import tkinter

        root = tkinter.Tk()
        root.withdraw()
        root.update_idletasks()
        root.destroy()
        del root
        gc.collect()
        return True
    except Exception:
        return False


HAS_DISPLAY = _display_available()


@unittest.skipUnless(HAS_DISPLAY, "需要可用的 DISPLAY")
class PageSmokeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Tk interpreters must be finalized on their creating thread. Cyclic
        # garbage from a destroyed test UI must not be collected by a later
        # database or voice worker when it happens to allocate Python objects.
        cls._gc_was_enabled=gc.isenabled();gc.disable()

    @classmethod
    def tearDownClass(cls):
        gc.collect()
        if cls._gc_was_enabled:gc.enable()

    def setUp(self):
        self._apps=[];self._initial_threads=set(threading.enumerate())

    def tearDown(self):
        for app in self._apps:
            attendance=getattr(app,'attendance',None)
            if attendance is not None:attendance.stop()
        for thread in set(threading.enumerate())-self._initial_threads:
            if thread.name in ('face-details','tts-voice-catalog','tts-preferences','attendance','Thread-1 (run)') or not thread.name.startswith(('MainThread','Dummy-')):
                thread.join(timeout=2)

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
        self._apps.append(app)
        app.config = config
        app.root = tk.Tk()
        app.root.withdraw()
        self.addCleanup(app.root.destroy)
        app._errors = 0
        app.data = DataFacade(config, on_error=lambda message: None)
        app.control = ControlService(config, on_log=lambda message: None,
                                     on_error=lambda message: None)
        app.log = lambda message: None
        app.report_exception = lambda message: None
        import queue
        callbacks=queue.Queue()
        app.post = lambda fn,critical=False: (callbacks.put(fn) or True)
        app.run_background = lambda name,fn,*args: True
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
        app._callbacks=callbacks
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

    def test_every_enabled_button_has_a_registered_command(self):
        from app.ui import PAGE_CLASSES
        app=self.build_app();count=0
        def walk(widget):
            nonlocal count
            if widget.winfo_class() in ('TButton','Button'):
                count+=1
                if str(widget.cget('state'))!='disabled':
                    self.assertTrue(widget.cget('command'),widget.cget('text'))
            for child in widget.winfo_children():walk(child)
        for page_cls in PAGE_CLASSES:
            page=page_cls(app.root,app)
            try:walk(page)
            finally:page.destroy()
        self.assertGreater(count,40)

    def _pump_until(self,app,predicate):
        import queue,time
        deadline=time.monotonic()+3
        while time.monotonic()<deadline:
            while True:
                try:app._callbacks.get_nowait()()
                except queue.Empty:break
            app.root.update()
            if predicate():return
            time.sleep(.01)
        self.fail('后台详情加载或资料刷新未完成')

    def test_person_and_event_buttons_load_real_photos_inside_the_app(self):
        import numpy as np
        from PIL import Image
        from pathlib import Path
        from app.ui.manage import ManagePage
        from app.ui.details import FaceDetailsWindow
        app=self.build_app();root=Path(app.config.storage.output_dir)
        (root/'snaps').mkdir(exist_ok=True)
        Image.new('RGB',(100,120),'green').save(root/'snaps/owner.png')
        app.data.store.save_owner('fixture','资料测试住户',np.ones(512,np.float32),phone='123',photo_path='snaps/owner.png')
        app.data.store.add_event('owner',owner_id='fixture',name='资料测试住户',score=.71,snap_path='snaps/owner.png')
        app.data._reload()
        page=ManagePage(app.root,app);self.addCleanup(page.destroy);page.reload()
        page.tree.selection_set('fixture')
        page.show_detail()
        windows=[win for win in app.root.winfo_children() if isinstance(win,FaceDetailsWindow)]
        self.assertEqual(len(windows),1);win=windows[0]
        self._pump_until(app,lambda:not win._loading)
        self.assertIsNotNone(win._photo)
        self.assertIn('资料测试住户',win.metadata.get('1.0','end'));win.close()
        event=page.history.get_children()[0];page.history.selection_set(event);page.open_history_snap()
        win=next(win for win in app.root.winfo_children() if isinstance(win,FaceDetailsWindow))
        self._pump_until(app,lambda:not win._loading)
        self.assertIsNotNone(win._photo)
        self.assertIn('0.71',win.metadata.get('1.0','end'));win.close()

    def test_edit_and_delete_buttons_refresh_only_the_isolated_test_database(self):
        import numpy as np
        from unittest.mock import patch
        from app.ui.manage import ManagePage
        app=self.build_app()
        app.run_background=lambda name,fn,*args:(fn() or True)
        app.data.store.save_owner('fixture','编辑前',np.ones(512,np.float32),phone='123')
        app.data._reload();page=ManagePage(app.root,app);self.addCleanup(page.destroy)
        page.reload();page.tree.selection_set('fixture')
        with patch('app.ui.manage.simpledialog.askstring',side_effect=['编辑后','456']):page.edit_selected()
        self._pump_until(app,lambda:page.status_label.cget('text')=='住户资料已更新')
        app.data._reload();page._refresh_if_changed()
        self.assertEqual(page.tree.item('fixture','values')[1],'编辑后')
        self.assertEqual(page.tree.item('fixture','values')[3],'456')
        with patch('app.ui.manage.messagebox.askyesno',return_value=False):page.delete_selected()
        self.assertEqual(len(app.data.store.owner_records()),1)
        with patch('app.ui.manage.messagebox.askyesno',return_value=True):page.delete_selected()
        self._pump_until(app,lambda:page.status_label.cget('text')=='住户已删除')
        app.data._reload();page._refresh_if_changed();self.assertFalse(page.tree.get_children())

    def test_attendance_create_start_sign_end_and_export_with_real_tk_buttons(self):
        import threading
        import numpy as np
        from pathlib import Path
        from types import SimpleNamespace
        from datetime import datetime,timedelta
        from unittest.mock import patch
        from app.services.attendance import AttendanceRepository,AttendanceService
        from app.ui.attendance import AttendancePage
        app=self.build_app()
        def background(name,fn,*args):threading.Thread(target=fn,daemon=True).start();return True
        app.run_background=background
        app.data.store.save_owner('fixture','考勤测试人员',np.ones(512,np.float32));app.data._reload()
        repo=AttendanceRepository(app.data.store.path,Path(app.config.storage.output_dir)/'exports')
        app.attendance=AttendanceService(repo,app.vision)
        app.attendance.start();self.addCleanup(app.attendance.stop)
        page=AttendancePage(app.root,app);self.addCleanup(page.destroy);self.addCleanup(page.on_hide);page.on_show()
        page.edit_group(True);win=page._editor
        def descendants(widget):
            result=[]
            for child in widget.winfo_children():result.append(child);result.extend(descendants(child))
            return result
        widgets=descendants(win);entries=[w for w in widgets if w.winfo_class()=='TEntry']
        entries[0].insert(0,'测试1班');entries[1].insert(0,'教学楼101')
        members=next(w for w in widgets if w.winfo_class()=='Treeview')
        save_button=next(w for w in widgets if w.winfo_class()=='TButton' and w.cget('text')=='保存分组与成员')
        # The editor now loads the selected attendance directory off Tk. Wait
        # for the real callback rather than assuming synchronous SQL on open.
        self._pump_until(app,lambda:members.exists('fixture') and str(save_button.cget('state'))=='normal')
        members.selection_set('fixture');save_button.invoke()
        self._pump_until(app,lambda:not win.winfo_exists() and len(page._groups)==1 and page._selected_group is not None and str(page.start_button.cget('state'))=='normal')
        page.start_button.invoke()
        self._pump_until(app,lambda:bool(page._sessions) and page._selected_session is not None)
        context,_=repo.active()
        entry=SimpleNamespace(owner_id='fixture',score=.8,is_owner=True,recognized=True,dense_state='owner')
        app.attendance.observe(context,[entry],10,False,datetime.now()+timedelta(seconds=1))
        page.refresh();self._pump_until(app,lambda:bool(page.roster.get_children()) and page.roster.item('fixture','values')[2]=='已到')
        self._pump_until(app,lambda:str(page.end_button.cget('state'))=='normal')
        with patch('app.ui.attendance.messagebox.askyesno',return_value=True):page.end_button.invoke()
        self._pump_until(app,lambda:repo.active()[0] is None)
        page.export_session();self._pump_until(app,lambda:bool(page.export_path.get()))
        self.assertTrue(Path(page.export_path.get()).is_file())
        page.copy_export_path();self.assertEqual(page.clipboard_get(),page.export_path.get())

    def test_recognition_hint_button_toggles_without_restarting_audio(self):
        import threading
        from pathlib import Path
        from unittest.mock import Mock
        from app.ui.voice import VoicePage
        app=self.build_app();app.config.path=Path(app.config.storage.output_dir)/'config.json';app.config.save()
        app.recognition_hints=Mock();app.stop_audio=Mock();app.start_audio=Mock()
        def background(name,fn,*args):threading.Thread(target=fn,daemon=True).start();return True
        app.run_background=background
        page=VoicePage(app.root,app);self.addCleanup(page.destroy)
        page.hint_button.invoke()
        self._pump_until(app,lambda:str(page.hint_button.cget('state'))=='normal')
        self.assertTrue(app.config.tts.recognition_hints_enabled);self.assertIn('开',page.hint_button.cget('text'))
        page.hint_button.invoke()
        self._pump_until(app,lambda:str(page.hint_button.cget('state'))=='normal')
        self.assertFalse(app.config.tts.recognition_hints_enabled);self.assertIn('关',page.hint_button.cget('text'))
        app.stop_audio.assert_not_called();app.start_audio.assert_not_called()


if __name__ == "__main__":
    unittest.main()
