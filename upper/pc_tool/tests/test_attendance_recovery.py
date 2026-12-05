"""Startup/recovery races use an isolated SQLite store and fake camera results."""
from datetime import datetime,timedelta
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

import numpy as np

from app.services.attendance import AttendanceRepository,AttendanceService
from opi_host.db import Store


class AttendanceRecoveryTest(unittest.TestCase):
    def wait_until(self,predicate,seconds=2.):
        deadline=time.monotonic()+seconds
        while time.monotonic()<deadline:
            if predicate():return
            time.sleep(.01)
        self.fail('attendance recovery did not settle')

    def repository(self):
        temporary=tempfile.TemporaryDirectory();self.addCleanup(temporary.cleanup)
        root=Path(temporary.name);store=Store(root)
        store.save_owner('one','测试人员',np.ones(512,np.float32))
        repo=AttendanceRepository(store.path,root/'exports')
        group=repo.save_group('测试班','班级',members=['one'])
        return repo,group

    def test_recovery_error_is_visible_and_retried_before_any_identity_read(self):
        allow=threading.Event();calls=[];marked=[]
        session={'id':'new-session','started_at':datetime.now().isoformat(),'member_ids':['one']}
        def recover(**kwargs):
            calls.append(kwargs)
            if not allow.is_set():raise sqlite3.OperationalError('database is locked')
            return 0
        repo=SimpleNamespace(interrupt_open=recover,active=Mock(return_value=(session,set())),
            mark=lambda *values:marked.append(values) or True)
        entry=SimpleNamespace(owner_id='one',score=.8,is_owner=True,recognized=True,dense_state='owner')
        vision=SimpleNamespace(latest_detections=Mock(return_value=([entry],10.,False)))
        errors=[];service=AttendanceService(repo,vision,errors.append);service.start();self.addCleanup(service.stop)
        self.wait_until(lambda:'恢复未完成' in service.snapshot()['error'])
        self.assertFalse(service.snapshot()['ready']);repo.active.assert_not_called();vision.latest_detections.assert_not_called()
        self.assertEqual(marked,[])
        allow.set();self.wait_until(lambda:service.snapshot()['ready'] and bool(marked))
        self.assertEqual(service.snapshot()['error'],'');self.assertGreaterEqual(len(calls),2)
        self.assertTrue(all(call.get('started_before') for call in calls));self.assertTrue(errors)

    def test_delayed_recovery_preserves_session_created_after_service_start(self):
        repo,group=self.repository();old=repo.start_session(group,'旧场次')
        allow=threading.Event();original=repo.interrupt_open
        def recover(*args,**kwargs):
            if 'started_before' in kwargs and not allow.is_set():raise sqlite3.OperationalError('busy')
            return original(*args,**kwargs)
        repo.interrupt_open=recover
        vision=SimpleNamespace(latest_detections=lambda:([],10.,False))
        service=AttendanceService(repo,vision);service.start();self.addCleanup(service.stop)
        self.wait_until(lambda:bool(service.snapshot()['error']))
        repo.end_session(old);time.sleep(.003);new=repo.start_session(group,'恢复期间新场次')
        allow.set();self.wait_until(lambda:(service.snapshot()['active'] or {}).get('id')==new)
        self.assertEqual(repo.active()[0]['id'],new)
        self.assertEqual(next(s for s in repo.sessions() if s['id']==old)['status'],'closed')

    def test_stop_during_slow_context_read_does_not_interrupt_a_newer_session(self):
        repo,group=self.repository();entered=threading.Event();release=threading.Event();block=threading.Event()
        original=repo.active
        def active():
            if block.is_set():entered.set();release.wait(2.)
            return original()
        repo.active=active
        vision=SimpleNamespace(latest_detections=Mock(return_value=([],10.,False)))
        service=AttendanceService(repo,vision);service.start();self.addCleanup(release.set);self.addCleanup(service.stop)
        self.wait_until(lambda:service.snapshot()['ready'])
        old=repo.start_session(group,'结束前场次');service.refresh()
        self.wait_until(lambda:(service.snapshot()['active'] or {}).get('id')==old)
        block.set();service.refresh();self.assertTrue(entered.wait(1.))
        service.stop();self.assertFalse(service.snapshot()['ready'])
        repo.end_session(old);new=repo.start_session(group,'新场次')
        release.set();service._thread.join(1.)
        self.assertFalse(service._thread.is_alive());self.assertEqual(original()[0]['id'],new)
        self.assertIsNone(service.snapshot()['active'])
        service.stop();self.assertEqual(original()[0]['id'],new)

    def test_stop_during_slow_recovery_does_not_claim_or_close_new_session(self):
        repo,group=self.repository();entered=threading.Event();release=threading.Event();original=repo.interrupt_open
        def recover(*args,**kwargs):
            if 'started_before' in kwargs:entered.set();release.wait(2.)
            return original(*args,**kwargs)
        repo.interrupt_open=recover
        vision=SimpleNamespace(latest_detections=Mock(return_value=([],10.,False)))
        service=AttendanceService(repo,vision);service.start();self.addCleanup(release.set);self.addCleanup(service.stop)
        self.assertTrue(entered.wait(1.));service.stop();new=repo.start_session(group,'停止恢复后新场次')
        release.set();service._thread.join(1.)
        self.assertFalse(service._thread.is_alive());self.assertEqual(repo.active()[0]['id'],new)
        vision.latest_detections.assert_not_called();self.assertIsNone(service.snapshot()['active'])

    def test_startup_recovery_interrupts_preexisting_open_session(self):
        repo,group=self.repository();old=repo.start_session(group,'上次未结束')
        time.sleep(.003)
        service=AttendanceService(repo,SimpleNamespace(latest_detections=lambda:([],10.,False)))
        service.start();self.addCleanup(service.stop);self.wait_until(lambda:service.snapshot()['ready'])
        self.assertIsNone(repo.active()[0]);self.assertEqual(repo.sessions()[0]['id'],old)
        self.assertEqual(repo.sessions()[0]['status'],'interrupted')


if __name__=='__main__':unittest.main()
