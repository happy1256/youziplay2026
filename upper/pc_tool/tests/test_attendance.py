import csv,json,tempfile,time,unittest
from datetime import datetime,timedelta,date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
import numpy as np
from opi_host.db import Store
from app.services.attendance import AttendanceRepository,AttendanceService,date_bounds
from app.services.attendance_dialog import AttendanceDialog

class AttendanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup);self.root=Path(self.tmp.name)
        self.store=Store(self.root)
        for key,name in [('one','甲'),('two','乙'),('other','组外人员')]:self.store.save_owner(key,name,np.ones(512,np.float32))
        self.repo=AttendanceRepository(self.store.path,self.root/'exports')
        self.group=self.repo.save_group('自动化1班','班级','教学楼201',members=['one','two'])
    def test_groups_can_overlap_and_failed_edit_is_atomic(self):
        dorm=self.repo.save_group('301寝室','寝室','1栋301',members=['one'])
        self.assertEqual(self.repo.members(dorm),{'one'});self.assertEqual(self.repo.members(self.group),{'one','two'})
        with self.assertRaises(ValueError):self.repo.save_group('不应保存','寝室',members=['missing'])
        self.assertEqual(len(self.repo.groups()),2)
        with self.assertRaises(ValueError):self.repo.save_group('不应覆盖','班级',group_id=self.group,members=['missing'])
        self.assertEqual(next(g for g in self.repo.groups() if g['id']==self.group)['name'],'自动化1班')
        self.assertEqual(self.repo.members(self.group),{'one','two'})
    def test_roster_is_snapshotted_and_only_one_session_can_be_active(self):
        session=self.repo.start_session(self.group,'第一节课')
        self.repo.set_members(self.group,['other']);self.store.update_owner_profile('one','改名','男','')
        self.assertEqual({r['name'] for r in self.repo.rows(session_id=session)},{'甲','乙'})
        with self.assertRaises(ValueError):self.repo.start_session(self.group)
        with self.assertRaises(ValueError):self.repo.archive_group(self.group)
    def test_confirmed_fresh_roster_only_once_and_no_writes_after_stop(self):
        session=self.repo.start_session(self.group);context,_=self.repo.active()
        service=AttendanceService(self.repo,None)
        entry=SimpleNamespace(owner_id='one',score=.73,is_owner=True,recognized=True,dense_state='owner')
        now=datetime.now()+timedelta(seconds=1)
        self.assertEqual(service.observe(context,[entry],301,False,now),0)
        self.assertEqual(service.observe(context,[entry],10,True,now),0)
        entry.dense_state='uncertain';self.assertEqual(service.observe(context,[entry],10,False,now),0)
        entry.dense_state='owner';entry.owner_id='other';self.assertEqual(service.observe(context,[entry],10,False,now),0)
        entry.owner_id='one';self.assertEqual(service.observe(context,[entry],10,False,now),1)
        self.assertEqual(service.observe(context,[entry],10,False,now),0)
        self.repo.end_session(session)
        self.assertFalse(self.repo.mark(session,'two',.75,now.isoformat(timespec='milliseconds')))
        statuses={r['owner_id']:r['attendance_status'] for r in self.repo.rows(session_id=session)}
        self.assertEqual(statuses,{'one':'已到','two':'待确认（已结束）'})
    def test_pre_session_exposure_does_not_sign_in_and_restart_interrupts(self):
        session=self.repo.start_session(self.group);context,_=self.repo.active()
        before=datetime.fromisoformat(context['started_at'])-timedelta(seconds=1)
        self.assertFalse(self.repo.mark(session,'one',.8,before.isoformat(timespec='milliseconds')))
        self.assertEqual(self.repo.interrupt_open(),1)
        self.assertTrue(all(r['attendance_status']=='待确认（已中断）' for r in self.repo.rows(session_id=session)))
        self.assertEqual(self.repo.interrupt_open(),0)
    def test_export_bom_formula_defense_unique_files_and_zero_range_feedback(self):
        self.store.update_owner_profile('one','=HYPERLINK("bad")','男','')
        session=self.repo.start_session(self.group)
        first=self.repo.export(session_id=session);second=self.repo.export(session_id=session)
        self.assertNotEqual(first['path'],second['path']);self.assertEqual(first['rows'],2)
        self.assertTrue(Path(first['path']).read_bytes().startswith(b'\xef\xbb\xbf'))
        with Path(first['path']).open(encoding='utf-8-sig',newline='') as stream:rows=list(csv.DictReader(stream))
        self.assertTrue(next(r['姓名'] for r in rows if r['人员编号']=='one').startswith("'="))
        self.assertEqual(rows[0]['考勤结果'],'未签到（进行中）')
        with self.assertRaises(ValueError):self.repo.export(self.group,'2000-01-01','2000-01-01')
        self.assertEqual(len(list((self.root/'exports').glob('*.csv'))),2)
    def test_lateness_and_historical_names_survive_owner_deletion(self):
        session=self.repo.start_session(self.group,late_minutes=5)
        context,_=self.repo.active();late=datetime.fromisoformat(context['started_at'])+timedelta(minutes=6)
        self.assertTrue(self.repo.mark(session,'one',.7,late.isoformat(timespec='milliseconds')))
        self.store.delete_owner('one')
        row=next(r for r in self.repo.rows(session_id=session) if r['owner_id']=='one')
        self.assertEqual(row['name'],'甲');self.assertEqual(row['attendance_status'],'迟到')
        self.assertEqual(self.repo.members(self.group),{'two'})
    def test_ai_queries_and_exports_only_deterministic_scopes(self):
        self.repo.start_session(self.group,'第一节课')
        exported=[];dialog=AttendanceDialog(self.repo,exported.append)
        self.assertIn('应到2人次',dialog.answer('今天自动化1班考勤怎么样'))
        answer=dialog.answer('导出自动化1班今天的考勤')
        self.assertIn('已导出',answer);self.assertEqual(len(exported),1)
        self.assertIn('已导出',dialog.answer('把自动化1班今天的数据导出来'))
        self.assertIn('甲',dialog.answer('自动化1班今天考勤谁没来'))
        self.assertTrue(Path(exported[0]['path']).is_file())
        self.assertEqual(dialog.answer('你好，讲个故事'),'')
        self.assertIn('日期无效',dialog.answer('导出自动化1班2026-13-01的考勤'))
    def test_ai_ambiguous_group_requires_clarification_and_preserves_export(self):
        self.repo.save_group('301寝室','寝室','1栋301',members=['one'])
        self.repo.start_session(self.group)
        dialog=AttendanceDialog(self.repo)
        self.assertIn('请明确',dialog.answer('导出今天的考勤'))
        self.assertFalse(list((self.root/'exports').glob('*.csv')))
        self.assertIn('已导出',dialog.answer('自动化1班'))
        self.assertIn('请明确',dialog.answer('导出2班今天的考勤'))
    def test_date_range_validation_and_no_marks_without_a_session(self):
        self.assertEqual(self.repo.active(),(None,set()))
        with self.assertRaises(ValueError):date_bounds('2026-11-20','2026-11-19')
        with self.assertRaises(ValueError):date_bounds('2020-01-01','2026-11-19')
        self.assertFalse(self.repo.mark('missing','one',.8,datetime.now().isoformat(timespec='milliseconds')))

    def test_ai_all_records_keeps_explicit_group_and_multiple_mentions_are_not_silently_narrowed(self):
        second=self.repo.save_group('1班','班级','另一教室',members=['other'])
        self.repo.start_session(self.group)
        self.repo.export=Mock(return_value={'path':'example.csv','rows':2,'sessions':1})
        dialog=AttendanceDialog(self.repo)
        self.assertIn('已导出',dialog.answer('导出自动化1班今天所有考勤'))
        self.assertEqual(self.repo.export.call_args.args[0],self.group)
        self.repo.export.reset_mock()
        self.assertIn('请明确',dialog.answer('导出1班和自动化1班今天的考勤'))
        self.repo.export.assert_not_called()
        self.repo.save_group('301寝室','寝室','1栋301',members=['one'])
        self.assertIn('请明确',dialog.answer('导出自动化1班和301寝室今天的考勤'))
        self.repo.export.assert_not_called()
        self.assertIn('已导出',dialog.answer('导出全部分组今天的考勤'))
        self.assertIsNone(self.repo.export.call_args.args[0])

    def test_ai_clarification_preserves_export_and_accepts_new_date(self):
        self.repo.save_group('301寝室','寝室','1栋301',members=['one'])
        self.repo.export=Mock(return_value={'path':'example.csv','rows':2,'sessions':1})
        dialog=AttendanceDialog(self.repo)
        self.assertIn('请明确',dialog.answer('导出今天的考勤'))
        self.assertIn('已导出',dialog.answer('自动化1班的考勤，昨天'))
        self.assertEqual(self.repo.export.call_args.args,(self.group,str(date.today()-timedelta(days=1)),str(date.today()-timedelta(days=1))))
        self.assertIn('已导出',dialog.answer('导出自动化1班明天的考勤'))
        self.assertEqual(self.repo.export.call_args.args[1],str(date.today()+timedelta(days=1)))

if __name__=='__main__':unittest.main()
