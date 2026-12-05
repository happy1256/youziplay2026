import tempfile,unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock,patch
from app.main import GuardApp
from app.ui.home import HomePage
from app.ui.manage import ManagePage
from app.ui.settings import SettingsPage
from app.ui.gimbal import GimbalPage
from app.ui.attendance import AttendancePage
from app.services.vision import FaceEntry
from app.ui.base import plan_compose
from core.config import Config

class UiActionsTest(unittest.TestCase):
    def test_attendance_refresh_requests_are_coalesced_without_losing_a_request(self):
        page=AttendancePage.__new__(AttendancePage);page.service=object();page._loading=True;page._refresh_requested=False
        page.refresh();self.assertTrue(page._refresh_requested)

    def test_attendance_old_date_results_are_not_rendered_over_new_filters(self):
        page=AttendancePage.__new__(AttendancePage);page._refresh_requested=True
        page._selected_group='class';page._selected_session=None;page.winfo_exists=lambda:True
        page.first=SimpleNamespace(get=lambda:'2026-11-19');page.last=SimpleNamespace(get=lambda:'2026-11-19')
        page.after_idle=Mock();page.refresh=Mock()
        page._loaded(([],[],[]),'class',None,1,('2026-11-18','2026-11-18'))
        page.after_idle.assert_called_once_with(page.refresh)
    def test_home_shortcuts_resolve_registered_page_names(self):
        app=GuardApp.__new__(GuardApp);app._current=None;app.log=Mock();app._pages={}
        page=Mock();app._pages['EnrollPage']=page;app._pages['SettingsPage']=page;app._pages['ManagePage']=page
        self.assertTrue(app.show_page('enroll'));self.assertTrue(app.show_page('settings'))
        self.assertTrue(app.show_page('面部管理'))
        self.assertFalse(app.show_page('unknown'));app.log.assert_called_once()

    def test_event_button_opens_the_selected_database_event(self):
        page=HomePage.__new__(HomePage);page.app=object();page.events_tree=Mock()
        page.events_tree.selection.return_value=['event-12'];page._event_records={'event-12':{'id':12}}
        with patch('app.ui.details.show_face_details') as show:page.open_event_detail()
        show.assert_called_once_with(page.app,'event',12)

    def test_preview_double_click_uses_the_displayed_frame_owner(self):
        page=HomePage.__new__(HomePage);page.app=SimpleNamespace(config=Config())
        original=FaceEntry((100,100,100,100),owner_id='first',is_owner=True)
        later=FaceEntry((300,100,150,150),owner_id='second',is_owner=True)
        page.renderer=SimpleNamespace(last_plan=plan_compose(640,480,640,480,max_size=(640,480),budget_pixels=999999),
            _last_entries=[original,later],_last_frame=object())
        with patch('app.ui.details.show_face_details') as show:
            page.open_preview_detail(SimpleNamespace(x=150,y=150))
        show.assert_called_once_with(page.app,'owner','first')

    def test_profile_edit_cancel_does_not_erase_existing_phone(self):
        page=ManagePage.__new__(ManagePage);page.app=SimpleNamespace(data=Mock())
        page.tree=Mock();page.tree.selection.return_value=['one'];page.tree.item.return_value=('one','A','男','123','date','model')
        with patch('app.ui.manage.simpledialog.askstring',side_effect=['B',None]):page.edit_selected()
        page.app.data.update_profile.assert_not_called()

    def test_invalid_settings_do_not_mutate_running_configuration(self):
        page=SettingsPage.__new__(SettingsPage);cfg=Config();page.app=SimpleNamespace(config=cfg)
        page.vars={('tts','volume'):(SimpleNamespace(get=lambda:'999'),int)};page.load_values=Mock()
        with patch('app.ui.settings.messagebox.showerror') as error:page.save()
        self.assertEqual(cfg.tts.volume,120);error.assert_called_once()

    def test_unsupported_firmware_never_receives_a_manual_movement(self):
        page=GimbalPage.__new__(GimbalPage)
        control=Mock();control.gimbal=SimpleNamespace(ready=lambda:True,firmware_version='1.22')
        page.app=SimpleNamespace(control=control)
        with patch('app.ui.gimbal.messagebox.showinfo') as info:page.jog(1,0)
        control.jog.assert_not_called();info.assert_called_once()

if __name__=='__main__':unittest.main()
