"""Mode switch refuses live sessions and rolls back failed config writes."""
import threading,unittest
from types import SimpleNamespace
from unittest.mock import Mock
from app.main import GuardApp
from core.config import Config,ConfigError

class ModeSwitchTests(unittest.TestCase):
    def test_demo_mode_does_not_coerce_false_string_to_true(self):
        for value in ('false','true',0,1,None):
            with self.assertRaises(ConfigError):Config.from_dict({'storage':{'attendance_demo_mode':value}})
        self.assertFalse(Config.from_dict({'storage':{'attendance_demo_mode':False}}).storage.attendance_demo_mode)
    def make_app(self):
        app=GuardApp.__new__(GuardApp);app._closing=False;app._attendance_mode_pending=False
        app._background_lock=threading.Lock();app._background={}
        app.config=SimpleNamespace(storage=SimpleNamespace(attendance_demo_mode=False),save=Mock())
        app.attendance=SimpleNamespace(repository=SimpleNamespace(active=Mock(return_value=(None,set()))))
        app.control=SimpleNamespace(stop_tracking=Mock());app.dialog=SimpleNamespace(cancel=Mock())
        app.run_background=lambda name,fn,*a:(fn(),True)[1]
        app.post=Mock(return_value=True);return app
    def test_active_register_refuses_switch_without_stopping_or_saving(self):
        app=self.make_app();app.attendance.repository.active.return_value=({'id':'live'},set())
        with self.assertRaises(ValueError):app.request_attendance_mode(True)
        app.config.save.assert_not_called();app.control.stop_tracking.assert_not_called()
        self.assertFalse(app._attendance_mode_pending)
    def test_config_failure_reverts_mode_and_does_not_restart(self):
        app=self.make_app();app.config.save.side_effect=OSError('disk unavailable')
        with self.assertRaises(OSError):app.request_attendance_mode(True)
        self.assertFalse(app.config.storage.attendance_demo_mode);app.post.assert_not_called()
    def test_switch_stops_control_cancels_dialog_then_posts_restart(self):
        app=self.make_app();self.assertTrue(app.request_attendance_mode(True))
        app.control.stop_tracking.assert_called_once();app.dialog.cancel.assert_called_once()
        app.config.save.assert_called_once();app.post.assert_called_once()
        self.assertTrue(app.config.storage.attendance_demo_mode)
    def test_busy_writer_refuses_switch(self):
        app=self.make_app();app._background['attendance-ui-action']=SimpleNamespace(is_alive=lambda:True)
        with self.assertRaises(ValueError):app.request_attendance_mode(True)
        app.attendance.repository.active.assert_not_called()

if __name__=='__main__':unittest.main()
