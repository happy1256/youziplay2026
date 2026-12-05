"""Business semantics from controlled fixtures, including the live-audit regressions."""
from contextlib import closing
from datetime import datetime
from pathlib import Path
import csv
import sqlite3
import tempfile
import unittest

from app.services.business_queries import BusinessQueries, parse_text
from app.services.attendance import AttendanceRepository


class BusinessQueryTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(); self.addCleanup(self.folder.cleanup)
        self.path = Path(self.folder.name) / 'business.db'
        self.now = datetime(2026, 11, 27, 15, 30)
        with self.connect() as db:
            db.executescript('''CREATE TABLE owners(owner_id TEXT PRIMARY KEY,name TEXT);
                CREATE TABLE events(event_time TEXT,kind TEXT,owner_id TEXT,name TEXT,stranger_id TEXT);
                CREATE TABLE strangers(stranger_id TEXT PRIMARY KEY,created_at TEXT,last_seen TEXT);''')
            db.executemany('INSERT INTO owners VALUES(?,?)', [('a','测试甲'),('b','测试乙'),('c','李明'),('d','李明远')])
            db.executemany('INSERT INTO events VALUES(?,?,?,?,?)', [
                ('2026-11-27T08:10:00','owner','a','测试甲',None),
                ('2026-11-27T08:11:00','owner','a','测试甲',None),
                ('2026-11-27T14:10:00','owner','b','测试乙',None),
                ('2026-11-26T09:10:00','owner','b','测试乙',None),
                ('2026-11-27T08:01:00','stranger',None,None,'s1'),
                ('2026-11-27T08:02:00','stranger',None,None,'s1'),
                ('2026-11-27T08:03:00','unrecognized',None,None,None),
                ('2026-11-26T08:01:00','stranger',None,None,'s2'),
                ('2026-11-26T08:02:00','stranger',None,None,'s3'),
                ('2026-11-26T08:03:00','weapon',None,None,None),
                ('2026-11-27T08:03:00','weapon_review',None,None,None)])
        self.repo = AttendanceRepository(self.path, Path(self.folder.name) / 'exports')
        self.engine = BusinessQueries(self.path, self.repo, clock=lambda: self.now)

    def connect(self):
        class Connection:
            def __enter__(outer):
                outer.db = sqlite3.connect(self.path); return outer.db
            def __exit__(outer, *exc):
                try:
                    if exc[0] is None: outer.db.commit()
                    else: outer.db.rollback()
                finally: outer.db.close()
        return Connection()

    def ask(self, text, previous=None, **kwargs):
        request = self.engine.parse(text, previous)
        self.assertIsNotNone(request, text)
        return self.engine.query(request, **kwargs)

    def group(self, key='g1', name='一班', members=('a','b'), kind='班级', location=''):
        return self.repo.save_group(name, kind, location, key, members)

    def session(self, key='s-closed', group='g1', day='2026-11-27', status='closed', members=('a','b'), seen=('a',)):
        with self.connect() as db:
            db.execute('INSERT INTO attendance_sessions VALUES(?,?,?,?,?,?,?,?,?,?)',
                (key,group,'一班','班级','','课程考勤',day+'T08:00:00',day+'T09:00:00' if status=='closed' else None,status,0))
            for member in members:
                name=db.execute('SELECT name FROM owners WHERE owner_id=?',(member,)).fetchone()[0]
                db.execute('INSERT INTO attendance_roster VALUES(?,?,?)',(key,member,name))
            for member in seen: db.execute('INSERT INTO attendance_marks VALUES(?,?,?,?)',(key,member,day+'T08:10:00',.8))

    def test_today_yesterday_and_three_days_do_not_alias(self):
        today = self.ask('今天识别到多少个陌生人？')
        yesterday = self.ask('昨天识别到多少个陌生人？')
        three = self.ask('最近3天识别到多少个陌生人？')
        self.assertEqual(today['details']['counts'], {'events':3,'merged_people':1,'unmerged_events':1})
        self.assertEqual(yesterday['details']['counts']['merged_people'], 2)
        self.assertEqual(three['details']['counts']['merged_people'], 3)
        self.assertFalse(today['details']['people_count_complete'])
        self.assertIn('不能把次数当人数', today['summary'])

    def test_alert_dates_and_review_are_distinct(self):
        today = self.ask('今天有什么异常告警？')['details']['counts']
        yesterday = self.ask('昨天有什么异常告警？')['details']['counts']
        self.assertEqual(today, {'confirmed_alerts':0,'pending_review':1})
        self.assertEqual(yesterday, {'confirmed_alerts':1,'pending_review':0})
        empty = self.engine.query({'intent':'alerts','calendar':'day_before_yesterday'})
        self.assertEqual(empty['status'],'no_data'); self.assertNotIn('均运行正常',empty['summary'])

    def test_both_person_word_orders_find_same_morning_record(self):
        a = self.ask('测试甲今早来过没有？')
        b = self.ask('今天早上测试甲来过没有？')
        self.assertEqual(a['details']['counts']['recognition_events'],2)
        self.assertEqual(a['details'], b['details'])
        afternoon = self.ask('今天早上测试乙来过没有？')
        self.assertEqual(afternoon['status'],'no_data')
        self.assertIn('不能据此认定', afternoon['summary'])

    def test_exact_name_precedes_substring_and_ambiguity_is_not_guessed(self):
        exact = self.engine.query({'intent':'person','person':'李明'})
        self.assertEqual(exact['details']['person']['owner_id'],'c')
        vague = self.engine.query({'intent':'person','person':'李'})
        self.assertEqual(vague['status'],'needs_clarification')
        unknown = self.engine.query({'intent':'person','person':'不存在的人'})
        self.assertEqual(unknown['status'],'needs_clarification')

    def test_name_is_a_bound_value_not_sql_or_wildcards(self):
        for person in ("a' OR 1=1 --", '%', '_'):
            result=self.engine.query({'intent':'person','person':person})
            self.assertEqual(result['status'],'needs_clarification')
        self.assertEqual(self.engine.query({'intent':'residents'})['details']['counts']['registered_residents'],4)

    def test_recognition_event_counts_are_not_people_or_passage_counts(self):
        result = self.ask('今天有多少人刷脸进门？')
        self.assertEqual(result['details']['counts']['recognition_events'],3)
        self.assertEqual(result['details']['counts']['recognized_people'],2)
        self.assertIn('不是进门次数',result['summary'])

    def test_absence_requires_a_group_and_session(self):
        no_groups=self.ask('现在还有多少人没到？')
        self.assertEqual(no_groups['status'],'needs_clarification')
        self.group()
        no_session=self.ask('一班今天还有多少人没到？')
        self.assertEqual(no_session['status'],'no_data')
        self.assertIn('没有考勤场次',no_session['summary'])
        self.assertNotIn('4位',no_session['summary'])

    def test_closed_open_and_interrupted_sessions_have_different_absence_meanings(self):
        self.group();self.session()
        self.session('s-open', status='open', seen=())
        self.session('s-interrupted', day='2026-11-26', status='interrupted', seen=())
        today=self.ask('一班今天还有多少人没到？')
        self.assertEqual(today['details']['counts'], {'sessions':2,'expected':4,'present':1,'confirmed_absent':0,'pending':3})
        self.assertEqual(today['details']['matching_rows'],3)
        yesterday=self.ask('一班昨天谁没到？')
        self.assertEqual(yesterday['details']['counts']['confirmed_absent'],0)
        self.assertEqual(yesterday['details']['counts']['pending'],2)

    def test_scope_is_session_roster_not_all_current_residents(self):
        self.group();self.session()
        with self.connect() as db:db.execute("UPDATE owners SET name='后来改名' WHERE owner_id='b'")
        result=self.ask('一班今天谁没到？')
        self.assertEqual(result['details']['counts']['expected'],2)
        self.assertEqual(result['details']['rows'][0]['name'],'测试乙')

    def test_group_names_with_substrings_and_duplicate_locations_need_clear_scope(self):
        self.group();self.group('g2','自动化一班',('c',))
        result=self.ask('查询自动化一班今天考勤')
        self.assertEqual(result['request']['group_id'],'g2')
        self.group('g3','一班',('d',),location='二楼')
        vague=self.engine.query({'intent':'attendance','group':'一班'})
        self.assertEqual(vague['status'],'needs_clarification')
        exact=self.engine.query({'intent':'attendance','group':'一班','location':'二楼'})
        self.assertEqual(exact['details']['group']['id'],'g3')

    def test_followup_date_preserves_previous_group_and_refreshes_data(self):
        self.group();self.session()
        first=self.ask('一班今天谁没到？')
        second=self.ask('那昨天呢？',first['request'])
        self.assertEqual(second['request']['group_id'],'g1')
        self.assertEqual(second['request']['start'],'2026-11-26')
        self.assertEqual(second['status'],'no_data')

    def test_comparison_uses_two_fresh_database_queries(self):
        result=self.ask('今天识别到多少个陌生人，和昨天比较？')
        comparison=result['details']['comparison']
        self.assertEqual(comparison['details']['counts']['merged_people'],2)
        self.assertEqual(comparison['difference']['merged_people'],-1)
        self.assertEqual(comparison['period']['start'],'2026-11-26')

    def test_comparison_with_empty_primary_period_still_states_both_periods(self):
        result=self.ask('前天识别到多少个陌生人，和昨天比较？')
        self.assertEqual(result['status'],'no_data')
        self.assertIn('11-25',result['summary']);self.assertIn('11-26',result['summary'])
        self.assertIn('0次',result['summary']);self.assertIn('2次',result['summary'])
        self.group();self.session(day='2026-11-26')
        result=self.ask('一班今天谁没到，和昨天比较？')
        self.assertEqual(result['status'],'no_data')
        self.assertIn('11-27无考勤场次',result['summary'])
        self.assertIn('11-26已到1、确认未到0、待确认1',result['summary'])

    def test_compare_yesterday_means_yesterday_even_for_a_multi_day_primary_period(self):
        result=self.engine.query({'intent':'strangers','days':3,'compare_yesterday':True})
        comparison=result['details']['comparison']
        self.assertEqual(comparison['period'],{'start':'2026-11-26','end':'2026-11-26'})
        self.assertEqual(comparison['details']['counts']['merged_people'],2)

    def test_catalog_followup_cannot_present_current_counts_as_historical_counts(self):
        first=self.engine.query({'intent':'residents'})
        self.assertEqual(first['status'],'ok')
        self.assertEqual(first['details']['counts']['registered_residents'],4)
        yesterday=self.ask('那昨天呢？',first['request'])
        self.assertEqual(yesterday['status'],'needs_clarification')
        self.assertIn('历史快照',yesterday['summary'])
        self.assertEqual(yesterday['details'],{})
        self.assertNotIn('登记4',yesterday['summary'])

    def test_catalog_current_requests_work_but_past_future_or_ranges_require_clarification(self):
        self.group()
        for intent in ('residents','groups'):
            for time_args in ({},{'calendar':'today'},{'days':1},{'start':'2026-11-27','end':'2026-11-27'}):
                self.assertEqual(self.engine.query(dict(intent=intent,**time_args))['status'],'ok')
            for time_args in ({'calendar':'yesterday'},{'calendar':'day_before_yesterday'},
                              {'calendar':'morning'},{'days':3},
                              {'start':'2026-11-26','end':'2026-11-27'},
                              {'start':'2026-11-28','end':'2026-11-28'}):
                result=self.engine.query(dict(intent=intent,**time_args))
                self.assertEqual(result['status'],'needs_clarification')
                self.assertIn('历史快照',result['summary'])
        first=self.engine.query({'intent':'groups'})
        yesterday=self.ask('那昨天呢？',first['request'])
        self.assertEqual(yesterday['status'],'needs_clarification')
        self.assertEqual(yesterday['details'],{})

    def test_person_morning_followup_keeps_person_and_time_of_day(self):
        first=self.ask('今天早上测试甲来过没有？')
        second=self.ask('那昨天呢？',first['request'])
        self.assertEqual(second['request']['person_id'],'a')
        self.assertEqual(second['request']['start'],'2026-11-26')
        self.assertEqual(second['request']['calendar'],'morning')
        self.assertEqual(second['status'],'no_data')

    def test_export_negation_never_creates_a_file_even_when_permission_is_supplied(self):
        self.group();self.session()
        request=self.engine.parse('不要导出只查一班今天考勤')
        self.assertFalse(request.get('export'))
        result=self.engine.query(request,allow_export=True)
        self.assertEqual(result['status'],'ok');self.assertNotIn('export',result['details'])
        self.assertFalse(Path(self.repo.export_dir).exists())

    def test_export_requires_explicit_permission_and_reuses_existing_repository(self):
        self.group();self.session()
        req=self.engine.parse('查询一班今天考勤，再导出表格')
        rejected=self.engine.query(req)
        self.assertEqual(rejected['status'],'needs_clarification')
        self.assertFalse(Path(self.repo.export_dir).exists())
        allowed=self.engine.query(req,allow_export=True)
        self.assertEqual(allowed['status'],'ok')
        self.assertEqual(allowed['details']['export']['rows'],2)
        self.assertTrue(Path(allowed['details']['export']['path']).is_file())

    def test_missing_roster_export_can_include_open_pending_and_closed_absent(self):
        self.group();self.session();self.session('s-open', status='open', seen=('a',))
        self.repo.confirm_absence('s-closed','b','隔离测试：人工确认')
        req=self.engine.parse('查一班今天谁没到，和昨天比，再导出表格')
        result=self.engine.query(req,allow_export=True)
        self.assertEqual(result['status'],'ok')
        self.assertEqual(result['details']['export']['rows'],2)
        with Path(result['details']['export']['path']).open(encoding='utf-8-sig',newline='') as f:rows=list(csv.reader(f))
        self.assertEqual(len(rows),3)
        self.assertTrue(any('确认缺勤' in row for row in rows))
        self.assertTrue(any('未签到（进行中）' in row for row in rows))

    def test_combined_query_compare_export_includes_both_periods(self):
        self.group();self.session();self.session('s-yesterday',day='2026-11-26',seen=())
        result=self.ask('查一班今天谁没到，和昨天比较，再导个表',allow_export=True)
        self.assertEqual(result['status'],'ok')
        self.assertEqual(result['details']['export']['rows'],3)
        self.assertEqual(result['details']['export']['sessions'],2)
        self.assertTrue(result['details']['export']['comparison_included'])

    def test_comparison_export_when_only_the_comparison_period_has_records(self):
        self.group();self.session(day='2026-11-26')
        result=self.ask('查一班今天谁没到，和昨天比较，再导个表',allow_export=True)
        self.assertEqual(result['status'],'ok')
        self.assertEqual(result['details']['export']['rows'],1)
        self.assertIn('查询期无场次',result['summary'])
        self.assertTrue(Path(result['details']['export']['path']).is_file())

    def test_current_person_requires_unique_fresh_identity_and_unknown_is_not_guessed(self):
        request=self.engine.parse('刚才识别到的人今天出现过几次？',current_person={'owner_id':'a','unique':True,'age_seconds':.2})
        self.assertEqual(request['person_id'],'a')
        self.assertEqual(self.engine.query(request)['details']['counts']['recognition_events'],2)
        stale=self.engine.parse('刚才识别到的人今天出现过几次？',current_person={'owner_id':'a','unique':True,'age_seconds':10})
        self.assertEqual(self.engine.query(stale)['status'],'needs_clarification')
        follow=self.engine.parse('他今天出现过几次？',previous={'intent':'person','person_id':'a'})
        self.assertEqual(follow['person_id'],'a')
        unknown=self.engine.parse('刚才识别到的人今天出现过几次？',previous={'intent':'person','person_id':'a'})
        self.assertEqual(self.engine.query(unknown)['status'],'needs_clarification')

    def test_invalid_dates_ranges_unknown_fields_and_missing_database_do_not_become_zero(self):
        for request in ({'intent':'recognitions','start':'2026-02-31'},
                        {'intent':'recognitions','start':'2026-11-28','end':'2026-11-27'},
                        {'intent':'recognitions','days':True},
                        {'intent':'recognitions','sql':'DELETE FROM owners'},
                        {'intent':'recognitions','days':32}):
            self.assertEqual(self.engine.query(request)['status'],'error')
        path=self.path.with_name('missing.db')
        self.assertEqual(BusinessQueries(path).query({'intent':'residents'})['status'],'error')
        self.assertFalse(path.exists())

    def test_read_queries_have_no_database_write_effect(self):
        with self.connect() as db:before=db.execute('SELECT total_changes()').fetchone()[0]
        self.ask('昨天有什么异常告警？');self.ask('今天早上测试甲来过没有？')
        with self.connect() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM owners').fetchone()[0],4)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM events').fetchone()[0],11)
        self.assertEqual(before,0)

    def session_pair(self):
        """Isolated same-day sessions; not fabricated production history."""
        self.group(name='演示班')
        self.session('previous', seen=('a',))
        self.session('current', status='open', seen=())
        with self.connect() as db:
            db.execute("UPDATE attendance_sessions SET group_name='演示班',title='上午演示' WHERE id='previous'")
            db.execute("UPDATE attendance_sessions SET group_name='演示班',title='当前演示',started_at='2026-11-27T10:00:00' WHERE id='current'")

    def test_closed_missing_requires_explicit_confirmation_and_revocation_refreshes_counts(self):
        self.group();self.session()
        before=self.ask('一班今天确认缺勤名单')
        self.assertEqual(before['details']['counts']['confirmed_absent'],0)
        self.assertEqual(before['details']['matching_rows'],0)
        self.assertEqual(before['details']['counts']['pending'],1)
        self.repo.confirm_absence('s-closed','b','隔离测试人工确认')
        confirmed=self.ask('一班今天确认缺勤名单')
        self.assertEqual(confirmed['details']['counts']['confirmed_absent'],1)
        self.assertEqual(confirmed['details']['matching_rows'],1)
        self.assertTrue(confirmed['details']['rows'][0]['absence_confirmed'])
        self.repo.revoke_absence('s-closed','b')
        pending=self.ask('一班今天待确认名单')
        self.assertEqual(pending['details']['counts']['confirmed_absent'],0)
        self.assertEqual(pending['details']['matching_rows'],1)

    def test_legacy_closed_roster_without_confirmation_table_stays_pending(self):
        self.group();self.session()
        with self.connect() as db:db.execute('DROP TABLE attendance_absence_confirmations')
        result=self.ask('一班今天谁没签到')
        self.assertEqual(result['details']['counts']['confirmed_absent'],0)
        self.assertEqual(result['details']['counts']['pending'],1)

    def test_current_previous_and_export_followup_preserve_same_day_session_ids(self):
        self.session_pair()
        self.repo.confirm_absence('previous','b','隔离测试')
        first=self.ask('演示班这场还有谁没签到？')
        self.assertEqual(first['request']['session_id'],'current')
        self.assertEqual(first['request']['list_status'],'missing')
        second=self.ask('和上一场相比呢？',first['request'])
        self.assertEqual(second['status'],'ok')
        self.assertEqual(second['request']['compare_session_id'],'previous')
        self.assertEqual(second['details']['comparison']['details']['counts']['confirmed_absent'],1)
        self.assertIn('当前演示',second['summary']);self.assertIn('上午演示',second['summary'])
        third=self.ask('把名单导出来。',second['request'],allow_export=True)
        self.assertEqual(third['request']['session_id'],'current')
        self.assertEqual(third['request']['compare_session_id'],'previous')
        self.assertEqual(third['details']['export']['rows'],3)
        self.assertTrue(third['evidence']['export']['ready'])
        with Path(third['details']['export']['path']).open(encoding='utf-8-sig',newline='') as f:rows=list(csv.reader(f))
        self.assertEqual(len(rows),4)
        self.assertEqual({row[3] for row in rows[1:]},{'当前演示','上午演示'})
        self.assertTrue(any('确认缺勤' in row for row in rows))

    def test_date_followup_clears_frozen_session_and_comparison_ids(self):
        self.session_pair()
        first=self.ask('演示班这场谁没签到')
        second=self.ask('和上一场相比呢',first['request'])
        yesterday=self.ask('那昨天呢',second['request'])
        self.assertEqual(yesterday['status'],'no_data')
        self.assertEqual(yesterday['request']['start'],'2026-11-26')
        self.assertNotIn('session_id',yesterday['request'])
        self.assertNotIn('compare_session_id',yesterday['request'])

    def test_current_without_open_session_is_no_data_and_latest_is_explicit(self):
        self.group();self.session()
        current=self.ask('一班这场谁没签到')
        self.assertEqual(current['status'],'no_data')
        self.assertIn('没有进行中',current['summary'])
        latest=self.ask('一班最近一场谁没签到')
        self.assertEqual(latest['status'],'ok')
        self.assertEqual(latest['request']['session_id'],'s-closed')

    def test_session_words_do_not_mask_incomplete_or_unsupported_day_ranges(self):
        self.group();self.session()
        for text in ('一班最近一场谁没签到','一班最新一场谁没签到'):
            self.assertEqual(self.ask(text)['request']['session_id'],'s-closed')
        from app.services.business_queries import NeedsClarification
        for text in ('查询最近32天考勤','查询一班最近一场最近40天考勤','查询最近几天考勤'):
            with self.assertRaises(NeedsClarification):self.engine.parse(text)

    def test_tied_session_timestamps_require_explicit_choice_instead_of_uuid_order(self):
        self.group();self.session('first');self.session('second',status='open',seen=())
        first=self.ask('一班这场谁没签到')
        other=self.ask('和上一场相比呢',first['request'])
        self.assertEqual(other['status'],'needs_clarification')
        self.assertIn('时间相同',other['summary'])

    def test_attendance_export_uses_transaction_snapshot_not_a_second_repository_read(self):
        from unittest.mock import patch
        self.group();self.session()
        req=self.engine.parse('导出一班今天考勤')
        with patch.object(self.repo,'rows',side_effect=AssertionError('must not reread')):
            result=self.engine.query(req,allow_export=True)
        self.assertEqual(result['status'],'ok')
        self.assertEqual(result['details']['export']['rows'],result['details']['counts']['expected'])
        self.assertNotIn('_export_rows',repr(result))
        self.assertIsNotNone(result['business_read_ms']);self.assertIsNotNone(result['export_ms'])

    def test_demo_attendance_reads_only_isolated_catalog_and_keeps_formal_event_queries(self):
        path=Path(self.folder.name)/'isolated-demo.db'
        with closing(sqlite3.connect(path)) as db,db:
            db.execute('CREATE TABLE owners(owner_id TEXT PRIMARY KEY,name TEXT)')
            db.executemany('INSERT INTO owners VALUES(?,?)',[('x','演示甲'),('y','演示乙')])
        repo=AttendanceRepository(path,Path(self.folder.name)/'demo-exports');repo.mode='demo'
        repo.save_group('独立演示班','班级','','demo-group',('x','y'))
        sid=repo.start_session('demo-group','隔离演示')
        with closing(sqlite3.connect(path)) as db,db:
            db.execute("UPDATE attendance_sessions SET started_at='2026-11-27T10:00:00' WHERE id=?",(sid,))
        engine=BusinessQueries(self.path,repo,clock=lambda:self.now)
        request=engine.parse('独立演示班这场谁没签到')
        result=engine.query(request)
        self.assertEqual(result['details']['counts']['expected'],2)
        self.assertEqual({r['name'] for r in result['details']['rows']},{'演示甲','演示乙'})
        self.assertEqual(result['evidence']['source_label'],'演示考勤数据库')
        self.assertEqual(engine.query({'intent':'residents'})['details']['counts']['registered_residents'],4)
        self.assertEqual(engine.query({'intent':'recognitions'})['details']['counts']['recognition_events'],3)
        with self.connect() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM attendance_sessions').fetchone()[0],0)

    def test_wrong_date_for_explicit_session_and_invalid_scope_are_not_silently_accepted(self):
        self.group();self.session()
        wrong=self.engine.query({'intent':'attendance','group_id':'g1','session_id':'s-closed','start':'2026-11-26','end':'2026-11-26'})
        self.assertEqual(wrong['status'],'needs_clarification')
        self.assertEqual(self.engine.query({'intent':'attendance','session_scope':'anything'})['status'],'error')
        self.assertEqual(self.engine.query({'intent':'recognitions','session_scope':'current'})['status'],'error')


if __name__=='__main__':unittest.main()
