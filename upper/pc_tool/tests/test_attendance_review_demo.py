"""Isolated register semantics and demo isolation; no camera or board access."""
import csv
from contextlib import closing
from datetime import datetime,timedelta,timezone
from pathlib import Path
import sqlite3
import tempfile
import unittest

import numpy as np

from app.services.attendance import AttendanceRepository
from app.services.attendance_dialog import AttendanceDialog
from app.services.demo_attendance import prepare_demo_repository,import_demo_owners
from opi_host.db import Store


class AttendanceReviewDemoTest(unittest.TestCase):
    def setUp(self):
        self.temporary=tempfile.TemporaryDirectory();self.addCleanup(self.temporary.cleanup)
        self.root=Path(self.temporary.name);self.store=Store(self.root/'formal')
        for owner,name in [('one','甲'),('two','乙'),('other','组外人员')]:
            self.store.save_owner(owner,name,np.ones(512,np.float32))
        self.repo=AttendanceRepository(self.store.path,self.root/'exports/formal')
        self.group=self.repo.save_group('演示班','班级',members=['one','two'])

    def test_closed_unmarked_people_remain_pending_until_reviewed_and_revocation_is_audited(self):
        session=self.repo.start_session(self.group)
        self.repo.end_session(session)
        rows=self.repo.rows(session_id=session)
        self.assertTrue(all(r['attendance_code']=='pending' for r in rows))
        self.assertTrue(all(r['attendance_status']=='待确认（已结束）' for r in rows))
        self.assertTrue(self.repo.confirm_absence(session,'one','现场核实'))
        first=next(r for r in self.repo.rows(session_id=session) if r['owner_id']=='one')
        self.assertEqual(first['attendance_status'],'确认缺勤')
        self.assertTrue(first['absence_confirmed']);self.assertEqual(first['confirmation_note'],'现场核实')
        self.assertFalse(self.repo.confirm_absence(session,'one','重复点击'))
        self.assertEqual(next(r for r in self.repo.rows(session_id=session) if r['owner_id']=='one')['confirmed_at'],first['confirmed_at'])
        today=datetime.now().date().isoformat()
        summary=self.repo.summary(self.group,today,today)
        self.assertEqual((summary['present'],summary['absent'],summary['pending']),(0,1,1))
        counts=self.repo.sessions()[0]
        self.assertEqual((counts['present'],counts['confirmed_absent'],counts['pending']),(0,1,1))
        self.assertTrue(self.repo.revoke_absence(session,'one','重新核实'))
        self.assertFalse(self.repo.revoke_absence(session,'one'))
        self.assertTrue(all(r['attendance_code']=='pending' for r in self.repo.rows(session_id=session)))
        with self.repo.connect() as db:
            actions=[r[0] for r in db.execute('SELECT action FROM attendance_absence_reviews ORDER BY id')]
            self.assertEqual(actions,['confirm','revoke'])
            self.assertEqual(db.execute('SELECT COUNT(*) FROM attendance_marks').fetchone()[0],0)

    def test_cannot_confirm_open_interrupted_present_or_non_roster_person(self):
        session=self.repo.start_session(self.group)
        with self.assertRaises(ValueError):self.repo.confirm_absence(session,'one')
        seen=datetime.now()+timedelta(seconds=1)
        self.assertTrue(self.repo.mark(session,'one',.8,seen.isoformat()))
        self.repo.end_session(session)
        with self.assertRaises(ValueError):self.repo.confirm_absence(session,'one')
        with self.assertRaises(ValueError):self.repo.confirm_absence(session,'other')
        with self.assertRaises(ValueError):self.repo.confirm_absence('missing','two')
        with self.assertRaises(ValueError):self.repo.confirm_absence(session,'two','bad\nnote')
        other=self.repo.start_session(self.group);self.repo.interrupt_open(session_id=other)
        with self.assertRaises(ValueError):self.repo.confirm_absence(other,'two')
        self.assertTrue(all(r['attendance_status']=='待确认（已中断）' for r in self.repo.rows(session_id=other)))

    def test_review_of_historical_snapshot_survives_owner_removal(self):
        session=self.repo.start_session(self.group);self.repo.end_session(session)
        self.store.delete_owner('one')
        self.assertTrue(self.repo.confirm_absence(session,'one'))
        row=next(r for r in self.repo.rows(session_id=session) if r['owner_id']=='one')
        self.assertEqual((row['name'],row['attendance_status']),('甲','确认缺勤'))

    def test_confirmation_and_audit_are_one_transaction(self):
        session=self.repo.start_session(self.group);self.repo.end_session(session)
        with self.repo.connect() as db:
            db.execute("CREATE TRIGGER reject_review BEFORE INSERT ON attendance_absence_reviews BEGIN SELECT RAISE(ABORT,'fixture'); END")
        with self.assertRaises(sqlite3.IntegrityError):self.repo.confirm_absence(session,'one')
        self.assertTrue(all(not row['absence_confirmed'] for row in self.repo.rows(session_id=session)))

    def test_csv_and_legacy_dialog_agree_with_explicit_reviews(self):
        session=self.repo.start_session(self.group);self.repo.end_session(session)
        dialog=AttendanceDialog(self.repo)
        self.assertIn('人工确认缺勤0人次',dialog.answer('今天演示班考勤情况'))
        self.assertIn('人员：无',dialog.answer('今天演示班确认缺勤名单'))
        self.repo.confirm_absence(session,'one')
        self.assertIn('人员：甲',dialog.answer('今天演示班确认缺勤名单'))
        with Path(self.repo.export(session_id=session)['path']).open(encoding='utf-8-sig',newline='') as stream:
            rows={r['人员编号']:r['考勤结果'] for r in csv.DictReader(stream)}
        self.assertEqual(rows,{'one':'确认缺勤','two':'待确认（已结束）'})

    def test_aware_observation_is_normalized_to_the_same_local_register_clock(self):
        session=self.repo.start_session(self.group)
        aware=(datetime.now().astimezone()+timedelta(seconds=1)).astimezone(timezone.utc)
        self.assertTrue(self.repo.mark(session,'one',.8,aware.isoformat()))
        row=next(r for r in self.repo.rows(session_id=session) if r['owner_id']=='one')
        self.assertIsNone(datetime.fromisoformat(row['seen_at']).tzinfo)
        self.assertEqual(row['attendance_status'],'已到')

    def test_demo_starts_empty_and_selected_import_copies_no_templates_or_events(self):
        before=self.store.path.read_bytes()
        target=self.root/'demo/attendance_demo.db'
        demo=prepare_demo_repository(self.store.path,target,self.root/'exports/demo')
        self.assertEqual(demo.mode,'demo');self.assertEqual(demo.people(),[]);self.assertEqual(demo.sessions(),[])
        result=import_demo_owners(demo,self.store.path,['one'])
        self.assertEqual(result['imported'],1);self.assertEqual(demo.people(),[{'owner_id':'one','name':'甲'}])
        with demo.connect() as db:
            self.assertEqual([r[1] for r in db.execute('PRAGMA table_info(owners)')],['owner_id','name'])
            self.assertIsNone(db.execute("SELECT name FROM sqlite_master WHERE name='events'").fetchone())
        group=demo.save_group('独立演示班','班级',members=['one']);session=demo.start_session(group)
        demo.end_session(session)
        reopened=prepare_demo_repository(self.store.path,target,self.root/'exports/demo')
        self.assertEqual(reopened.sessions()[0]['id'],session)
        self.assertFalse(any(g['name']=='独立演示班' for g in self.repo.groups()))
        self.assertEqual(self.store.path.read_bytes(),before)

    def test_demo_refuses_a_production_target_and_import_is_atomic(self):
        with self.assertRaises(ValueError):prepare_demo_repository(self.store.path,self.store.path,self.root/'exports')
        with self.assertRaises(ValueError):prepare_demo_repository(self.store.path,self.repo.path,self.root/'exports')
        unrelated=self.root/'unrelated.db'
        with closing(sqlite3.connect(unrelated)) as db:
            with db:db.execute('CREATE TABLE preserved(value TEXT)')
        original=unrelated.read_bytes()
        with self.assertRaises(ValueError):prepare_demo_repository(self.store.path,unrelated,self.root/'exports')
        self.assertEqual(unrelated.read_bytes(),original)
        demo=prepare_demo_repository(self.store.path,self.root/'demo/attendance_demo.db',self.root/'exports/demo',owner_ids=['one'])
        with self.assertRaises(ValueError):import_demo_owners(demo,self.store.path,['two','missing'])
        self.assertEqual(demo.people(),[{'owner_id':'one','name':'甲'}])
        with self.assertRaises(ValueError):import_demo_owners(self.repo,self.store.path,['one'])


if __name__=='__main__':unittest.main()
