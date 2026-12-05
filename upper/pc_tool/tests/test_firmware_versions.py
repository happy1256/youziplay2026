"""Firmware capability regression tests use fake UI/serial, never real motors."""
import struct
import unittest
from types import SimpleNamespace
from unittest.mock import Mock,patch

from core.config import Config
from core.protocol import c30d
from links.base import LinkConfig
from links.gimbal_serial import GimbalLink,GimbalParams
from app.services.control import ControlService
from app.ui.gimbal import GimbalPage
from app.ui.home import HomePage
from tests.test_c30d_v2 import Wire,hello,status


class FirmwareVersionsTest(unittest.TestCase):
    def test_numeric_versions_and_unknown_values_do_not_confuse_capabilities(self):
        cases=[('1.21',False,True),('1.22',True,False),('1.23',True,False),
               ('1.22.0',True,False),('v1.23',True,False),(' 1.23.4 ',True,False),
               ('2.0',True,False),('1.9',False,True),('1.2',False,True),
               ('',False,False),(None,False,False),('unknown',False,False),
               ('1.22-dev',False,False),('1..23',False,False),(1.23,False,False)]
        link=GimbalLink(LinkConfig(port='fake'),GimbalParams(auto_scan=False))
        for version,micro,position in cases:
            with self.subTest(version=version):
                self.assertEqual(c30d.is_microstep_firmware(version),micro)
                self.assertEqual(c30d.supports_position_firmware(version),position)
                link.firmware_version=version
                self.assertEqual(link.supports_microstep_controls(),micro)
        self.assertEqual(c30d.parse_firmware_version('v1.23.4'),(1,23,4))
        self.assertFalse(c30d.firmware_at_least(None,1,12))
        self.assertFalse(c30d.firmware_at_least('unknown',1,12))

    def test_1_23_still_sends_all_four_unchanged_microstep_directions(self):
        for version in ((1,21),(1,22),(1,23)):
            with self.subTest(version=version):
                wire=Wire();now=100.
                params=GimbalParams(auto_scan=False,microstep_pulses=(56,56,56,56),microstep_degrees=(.4,)*4)
                link=GimbalLink(LinkConfig(port='fake'),params,clock=lambda:now)
                link._transport=wire;link.on_connected();wire.inbox.extend(hello(version=version)+status())
                for _ in range(6):link.io_cycle()
                frames=[frame for frame in wire.writes if frame[:2]==bytes((c30d.CMD_FRAME_HEAD,c30d.CMD_MICROSTEP_CONFIG))]
                expected=0 if version==(1,21) else 4
                self.assertEqual(len(frames),expected)
                if frames:
                    self.assertEqual([struct.unpack('>Bhhh',frame[1:8]) for frame in frames],
                        [(0x18,slot,56,40) for slot in range(4)])
                self.assertEqual(params.microstep_pulses,(56,56,56,56))
                self.assertEqual(params.microstep_degrees,(.4,)*4)

    def test_link_refuses_legacy_search_for_microstep_or_unknown_versions(self):
        for version in ('1.21','1.22','1.23','unknown','',None):
            with self.subTest(version=version):
                link=GimbalLink(LinkConfig(port='fake'),GimbalParams(auto_scan=False));link.firmware_version=version
                link.set_search(True)
                self.assertEqual(link._search,version=='1.21')
                self.assertEqual(bool(link._commands),version=='1.21')
        link=GimbalLink(LinkConfig(port='fake'),GimbalParams(auto_scan=False));link.firmware_version='1.21'
        link.set_search(True);link.firmware_version='1.23';link.set_search(False)
        self.assertFalse(link._search)
        self.assertEqual(link._commands[-1],c30d.build_cmd_frame(c30d.CMD_SEARCH,0))

    def test_gimbal_manual_controls_and_home_center_fail_closed(self):
        for version in ('1.21','1.22','1.23','unknown','',None):
            with self.subTest(version=version):
                control=Mock();control.gimbal=SimpleNamespace(ready=lambda:True,firmware_version=version)
                app=SimpleNamespace(control=control)
                gimbal=GimbalPage.__new__(GimbalPage);gimbal.app=app
                home=HomePage.__new__(HomePage);home.app=app
                with patch('app.ui.gimbal.messagebox.showinfo'),patch('app.ui.home.messagebox.showinfo'):
                    self.assertEqual(gimbal._manual_allowed(),version=='1.21');home.center_gimbal()
                self.assertEqual(control.center.call_count,1 if version=='1.21' else 0)
                self.assertEqual(control.stop_tracking.call_count,1 if version=='1.21' else 0)

    def test_rendered_manual_buttons_remain_disabled_after_1_23_upgrade(self):
        for version in ('1.21','1.22','1.23','unknown','',None):
            with self.subTest(version=version):
                page=GimbalPage.__new__(GimbalPage)
                snapshot=dict(gimbal=dict(healthy=True,state='online',port='fake',dry_run=False,handshake_state='ok',
                    battery_mv=None,actual_pan=0,actual_tilt=0,stats={'tx_frames':0,'rx_frames':0},firmware_version=version,
                    protocol_version='2',error='',observation=None),tracking=False,tracking_info={})
                page.app=SimpleNamespace(control=SimpleNamespace(snapshot=lambda:snapshot))
                page._manual_buttons=[Mock()];page._pid_buttons=[];page._diagnostic_result='';page.axis_labels=[]
                for name in ('link_label','stats_label','diag_label','monitor_label','tracking_label'):setattr(page,name,Mock())
                page.refresh()
                page._manual_buttons[0].configure.assert_called_once_with(state='normal' if version=='1.21' else 'disabled')

    def test_lost_target_cannot_reenable_mechanical_search_on_new_firmware(self):
        for version in ('1.21','1.22','1.23','unknown','',None):
            with self.subTest(version=version):
                service=ControlService(Config());iterations=[0];search=[]
                service._track_stop=SimpleNamespace(is_set=lambda:iterations[0]>=5,
                    wait=lambda _:iterations.__setitem__(0,iterations[0]+1))
                service.gimbal=SimpleNamespace(firmware_version=version,tracking=False,ready=lambda:True,
                    set_search=lambda enabled:search.append(enabled),set_visual_error=lambda *a,**kw:None,
                    pose=lambda:{'pan':0.,'tilt':0.})
                camera=SimpleNamespace(latest_with_age=lambda:(SimpleNamespace(shape=(480,640,3)),.01))
                vision=SimpleNamespace(analyzer_running=True,latest_tracking_sample=lambda:([],10.,False,1,(480,640)))
                with patch('app.services.control.time.monotonic',side_effect=lambda:100.+iterations[0]*.5):
                    service._track_loop(camera,vision)
                self.assertEqual(True in search,version=='1.21')
                self.assertEqual(service._tracking_info['recovery_phase'],'searching' if version=='1.21' else 'search_unavailable')

if __name__=='__main__':unittest.main()
