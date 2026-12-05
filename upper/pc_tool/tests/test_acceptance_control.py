"""Lease/race tests use fake control; Unix integration never opens hardware."""
import json
import os
from pathlib import Path
import socket
import stat
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from app.services.acceptance import AcceptanceControl, start_acceptance


class Clock:
    def __init__(self):self.value=10.
    def __call__(self):return self.value
    def advance(self,seconds):self.value+=seconds


class FakeControl:
    def __init__(self):
        self.tracking=False;self._track_thread=None
        self.gimbal=SimpleNamespace(ready=lambda:True)
        self.started=0;self.stopped=0
    def start_tracking(self,camera,vision):
        self.started+=1;self.tracking=True;self._track_thread=object();return True
    def stop_tracking(self):
        self.stopped+=1;self.tracking=False;self._track_thread=None
    def snapshot(self):
        return {'gimbal':{'state':'online'},'voice':'disabled','tracking':self.tracking,'tracking_info':{}}


class FakeApp:
    def __init__(self,queued=False):
        self.control=FakeControl();self.queued=queued;self.callbacks=[];self.posted=threading.Event()
        self.camera_age=.01;self.face_age=15.;self.face_stale=False;self.face_shape=(480,640)
        self.entries=[SimpleNamespace(box=(220,120,90,100))]
        self.camera=SimpleNamespace(latest_with_age=lambda:(object(),self.camera_age),
                                    stats=lambda:{'state':'online','frames':10})
        self.vision=SimpleNamespace(
            latest_tracking_sample=lambda:(self.entries,self.face_age,self.face_stale,3,self.face_shape),
            status=lambda:{'ready':True,'faces':len(self.entries),'detect_fps':10.,'detect_ms':20.,
                           'analyzed_frames':10,'error':'','roi_active':True,
                           'detection_region':[160,80,200,250],'detection_width':960},
            latest_detections=lambda:([],self.face_age,self.face_stale))
    def post(self,action,critical=False):
        if self.queued:self.callbacks.append(action);self.posted.set()
        else:action()
        return True


def controller(app=None,clock=None):
    obj=AcceptanceControl.__new__(AcceptanceControl)
    obj.app=app or FakeApp();obj.clock=clock or Clock();obj.lock=threading.RLock()
    obj.closed=False;obj.generation=0;obj.deadline=0.;obj.owned=False;obj.pending=False
    obj.starting=False;obj.owned_thread=None;obj.stop_event=threading.Event()
    return obj


class AcceptanceLeaseTest(unittest.TestCase):
    def test_ui_inspection_cannot_request_arbitrary_pages_or_motion_actions(self):
        endpoint=controller()
        with self.assertRaises(ValueError):endpoint.dispatch({'op':'ui_show','page':'track_start'})
        with self.assertRaises(ValueError):endpoint.dispatch({'op':'ui_detail','kind':'delete','id':'resident'})
        self.assertEqual(endpoint.app.control.started,0)

    def queued_start(self,endpoint):
        result=[]
        def call():
            try:result.append(endpoint.dispatch({'op':'track_start'}))
            except Exception as exc:result.append(exc)
        thread=threading.Thread(target=call,daemon=True);thread.start()
        self.assertTrue(endpoint.app.posted.wait(.5))
        return thread,result

    def test_lost_renewal_synchronously_stops_owned_tracking(self):
        endpoint=controller();self.assertTrue(endpoint.dispatch({'op':'track_start'})['ok'])
        endpoint.clock.advance(.74);self.assertFalse(endpoint._lease_tick())
        endpoint.clock.advance(.02);self.assertTrue(endpoint._lease_tick())
        self.assertEqual(endpoint.app.control.stopped,1)
        self.assertFalse(endpoint.app.control.tracking);self.assertFalse(endpoint.owned)
        endpoint._lease_tick();self.assertEqual(endpoint.app.control.stopped,1)

    def test_renewal_is_bounded_and_expired_lease_cannot_be_revived(self):
        endpoint=controller();endpoint.dispatch({'op':'track_start','lease_seconds':999})
        self.assertLessEqual(endpoint.deadline-endpoint.clock(),1.)
        endpoint.clock.advance(.5);endpoint.dispatch({'op':'track_renew','lease_seconds':999})
        self.assertLessEqual(endpoint.deadline-endpoint.clock(),1.)
        endpoint.clock.advance(.5);self.assertFalse(endpoint._lease_tick())
        endpoint.clock.advance(.3)
        with self.assertRaises(ValueError):endpoint.dispatch({'op':'track_renew'})
        self.assertTrue(endpoint._lease_tick());self.assertFalse(endpoint.app.control.tracking)

    def test_pending_start_expiry_cannot_start_later_or_stop_manual_tracking(self):
        endpoint=controller(FakeApp(queued=True))
        thread,result=self.queued_start(endpoint)
        endpoint.app.control.tracking=True  # A user started a different task while Tk was delayed.
        endpoint.clock.advance(1.);self.assertTrue(endpoint._lease_tick())
        self.assertEqual(endpoint.app.control.stopped,0)
        endpoint.app.callbacks.pop()();thread.join(.5)
        self.assertFalse(thread.is_alive());self.assertFalse(result[0]['ok'])
        self.assertEqual(endpoint.app.control.started,0);self.assertTrue(endpoint.app.control.tracking)

    def test_explicit_stop_revokes_an_already_queued_start(self):
        endpoint=controller(FakeApp(queued=True));thread,result=self.queued_start(endpoint)
        endpoint.dispatch({'op':'stop'});endpoint.app.callbacks.pop()();thread.join(.5)
        self.assertEqual(endpoint.app.control.started,0)
        self.assertEqual(endpoint.app.control.stopped,1);self.assertFalse(result[0]['ok'])

    def test_callback_rechecks_camera_freshness_before_moving(self):
        endpoint=controller(FakeApp(queued=True));thread,result=self.queued_start(endpoint)
        endpoint.app.camera_age=.9
        endpoint.app.callbacks.pop()();thread.join(.5)
        self.assertEqual(endpoint.app.control.started,0)
        self.assertFalse(result[0]['ok']);self.assertIn('画面不新鲜',result[0]['error'])
        self.assertFalse(endpoint.pending);self.assertFalse(endpoint.owned)

    def test_watchdog_can_revoke_during_a_slow_start_and_late_start_is_stopped(self):
        endpoint=controller();entered=threading.Event();release=threading.Event();result=[]
        def slow_start(*args):
            entered.set();release.wait(1.)
            endpoint.app.control.tracking=True;return True
        endpoint.app.control.start_tracking=slow_start
        thread=threading.Thread(target=lambda:result.append(endpoint.dispatch({'op':'track_start'})),daemon=True)
        thread.start();self.assertTrue(entered.wait(.5))
        try:
            endpoint.clock.advance(1.)
            ticker=threading.Thread(target=endpoint._lease_tick,daemon=True);ticker.start();ticker.join(.3)
            self.assertFalse(ticker.is_alive(),'watchdog must not wait for the blocked Tk start')
            self.assertEqual(endpoint.app.control.stopped,1)
            with self.assertRaises(ValueError):endpoint.dispatch({'op':'track_start'})
        finally:release.set();thread.join(.5)
        self.assertFalse(endpoint.app.control.tracking);self.assertFalse(result[0]['ok'])
        self.assertGreaterEqual(endpoint.app.control.stopped,2)

    def test_watchdog_does_not_stop_a_replaced_user_tracking_thread(self):
        endpoint=controller();endpoint.dispatch({'op':'track_start'})
        endpoint.app.control._track_thread=object()
        endpoint.clock.advance(1.);endpoint._lease_tick()
        self.assertEqual(endpoint.app.control.stopped,0);self.assertFalse(endpoint.owned)

    def test_invalid_camera_or_face_samples_and_unready_link_never_start(self):
        cases=[('camera_age',float('nan')),('camera_age',-.1),('camera_age',.3),
               ('face_age',float('inf')),('face_age',float('nan')),('face_age',-.1),
               ('face_age',301.),('face_stale',True),('face_shape',(0,0)),('entries',[])]
        for name,value in cases:
            with self.subTest(field=name,value=value):
                endpoint=controller();setattr(endpoint.app,name,value)
                with self.assertRaises(ValueError):endpoint.dispatch({'op':'track_start'})
                self.assertEqual(endpoint.app.control.started,0)
        endpoint=controller();endpoint.app.control.gimbal.ready=lambda:False
        with self.assertRaises(ValueError):endpoint.dispatch({'op':'track_start'})
        endpoint=controller();endpoint.app.vision.status=lambda:{'ready':False}
        with self.assertRaises(ValueError):endpoint.dispatch({'op':'track_start'})

    def test_existing_manual_tracking_is_not_claimed(self):
        endpoint=controller();endpoint.app.control.tracking=True
        with self.assertRaises(ValueError):endpoint.dispatch({'op':'track_start'})
        self.assertFalse(endpoint.owned);self.assertEqual(endpoint.app.control.stopped,0)

    def test_status_exposes_only_identity_result_not_names_or_vectors(self):
        endpoint=controller()
        entry=SimpleNamespace(dense_state='owner',score=.72,is_owner=True,
                              name='PRIVATE_PERSON',owner_id='PRIVATE_ID',vector='PRIVATE_TEMPLATE')
        endpoint.app.vision.latest_detections=lambda:([entry],20.,False)
        status=endpoint.dispatch({'op':'status'})
        self.assertEqual(status['state']['identity']['samples'],
                         [{'dense_state':'owner','score':.72,'is_owner':True}])
        self.assertTrue(status['state']['vision']['roi_active'])
        self.assertNotIn('PRIVATE_',json.dumps(status));json.dumps(status,allow_nan=False)

    def test_close_revokes_pending_start_and_is_idempotent(self):
        endpoint=controller(FakeApp(queued=True));thread,result=self.queued_start(endpoint)
        with tempfile.TemporaryDirectory() as tmp:
            endpoint.path=Path(tmp)/'absent.sock';endpoint.socket_identity=(0,0)
            endpoint.server=SimpleNamespace(shutdown=Mock(),server_close=Mock())
            endpoint.close();endpoint.close()
            endpoint.app.callbacks.pop()();thread.join(.5)
            self.assertTrue(endpoint.closed);self.assertTrue(endpoint.stop_event.is_set())
            self.assertEqual(endpoint.app.control.started,0)
            endpoint.server.shutdown.assert_called_once();endpoint.server.server_close.assert_called_once()
            self.assertFalse(result[0]['ok'])

    def test_close_without_owned_tracking_does_not_stop_manual_task(self):
        endpoint=controller();endpoint.app.control.tracking=True
        with tempfile.TemporaryDirectory() as tmp:
            endpoint.path=Path(tmp)/'absent.sock';endpoint.socket_identity=(0,0)
            endpoint.server=SimpleNamespace(shutdown=lambda:None,server_close=lambda:None)
            endpoint.close()
        self.assertEqual(endpoint.app.control.stopped,0)

    def test_optional_hook_is_disabled_without_a_socket_path(self):
        self.assertIsNone(start_acceptance(FakeApp(),''))


@unittest.skipUnless(os.name=='posix' and hasattr(socket,'AF_UNIX'),'Unix permission tests run on Linux')
class AcceptanceUnixSocketTest(unittest.TestCase):
    def test_socket_is_private_serves_status_and_removes_only_own_path_on_close(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'accept.sock';endpoint=AcceptanceControl(FakeApp(),path)
            try:
                self.assertEqual(stat.S_IMODE(path.stat().st_mode),0o600)
                with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as client:
                    client.settimeout(1.);client.connect(str(path));client.sendall(b'{"op":"status"}\n')
                    response=client.makefile('rb').readline()
                    self.assertTrue(json.loads(response)['ok'])
                with self.assertRaisesRegex(RuntimeError,'已在使用'):AcceptanceControl(FakeApp(),path)
            finally:endpoint.close()
            self.assertFalse(path.exists())

    def test_real_watchdog_stops_when_client_stops_renewing(self):
        with tempfile.TemporaryDirectory() as tmp:
            endpoint=AcceptanceControl(FakeApp(),Path(tmp)/'accept.sock')
            try:
                self.assertTrue(endpoint.dispatch({'op':'track_start'})['ok'])
                deadline=time.monotonic()+1.1
                while endpoint.app.control.tracking and time.monotonic()<deadline:time.sleep(.01)
                self.assertFalse(endpoint.app.control.tracking)
                self.assertEqual(endpoint.app.control.stopped,1)
            finally:endpoint.close()

    def test_an_existing_file_is_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'not-a-socket';path.write_text('preserve')
            with self.assertRaisesRegex(RuntimeError,'普通文件'):AcceptanceControl(FakeApp(),path)
            self.assertEqual(path.read_text(),'preserve')


if __name__=='__main__':unittest.main()
