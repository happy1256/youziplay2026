import json,sqlite3,tempfile,threading,time,types,unittest
from datetime import datetime,timedelta
from pathlib import Path
from contextlib import contextmanager
from unittest.mock import patch,MagicMock
from app.services.backend_summary import read_summary,query_intent,period_args,answer_summary,SummaryUnavailable
from app.services.local_dialog import ConversationService
from core.config import Config

class LiveSummaryTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.path=Path(self.tmp.name)/'actual.db';self.now=datetime(2026,11,13,10,30)
        with self.connection() as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.executescript('''
            CREATE TABLE owners(owner_id TEXT PRIMARY KEY,name TEXT,photo_path TEXT,dense_embedding BLOB,created_at TEXT,updated_at TEXT);
            CREATE TABLE strangers(stranger_id TEXT PRIMARY KEY,description TEXT,created_at TEXT,last_seen TEXT);
            CREATE TABLE events(event_time TEXT,kind TEXT,stranger_id TEXT,name TEXT,snap_path TEXT);
            CREATE TABLE dialog_history(event_time TEXT,role TEXT,content TEXT);
            CREATE TABLE memories(event_time TEXT,content TEXT);
            ''')
    @contextmanager
    def connection(self):
        db=sqlite3.connect(self.path)
        try:
            with db:yield db
        finally:db.close()
    def resident(self,key='one',at=None):
        at=(at or self.now-timedelta(minutes=1)).isoformat()
        with self.connection() as db:db.execute('INSERT INTO owners VALUES(?,?,?,?,?,?)',
            (key,'private-name','private-photo',b'0'*512,at,at))
    def event(self,kind='owner',days=0,stranger_id=None):
        at=self.now-timedelta(days=days,minutes=1)
        with self.connection() as db:db.execute('INSERT INTO events VALUES(?,?,?,?,?)',
            (at.isoformat(),kind,stranger_id,'private-name','private-image'))
    def snapshot(self,**kwargs):return read_summary(self.path,now=self.now,**kwargs)
    def test_direct_count_changes_immediately_after_insert_and_delete(self):
        self.assertEqual(self.snapshot()['counts']['owners'],0)
        self.resident();self.assertEqual(self.snapshot()['counts']['owners'],1)
        self.resident('two');self.assertEqual(self.snapshot()['counts']['owners'],2)
        with self.connection() as db:db.execute('DELETE FROM owners')
        self.assertEqual(self.snapshot()['counts']['owners'],0)
    def test_summary_does_not_return_identity_features_or_message_content(self):
        self.resident();self.event()
        with self.connection() as db:db.execute('INSERT INTO dialog_history VALUES(?,?,?)',
            ((self.now-timedelta(minutes=1)).isoformat(),'user','private-message'))
        value=json.dumps(self.snapshot())
        for private in ('private-name','private-photo','private-image','private-message','00000000'):self.assertNotIn(private,value)
        self.assertEqual(self.snapshot()['resident_profiles']['with_dense_feature'],1)
    def test_missing_database_is_not_created_or_reported_as_zero(self):
        missing=self.path.with_name('wrong.db')
        with self.assertRaises(SummaryUnavailable):read_summary(missing)
        self.assertFalse(missing.exists())
    def test_sql_errors_do_not_become_empty_success(self):
        with self.connection() as db:db.execute('DROP TABLE owners')
        with self.assertRaises(SummaryUnavailable):self.snapshot()
    def test_calendar_today_does_not_mean_rolling_twenty_four_hours(self):
        self.resident('yesterday',self.now-timedelta(hours=12));self.resident('today')
        s=self.snapshot(calendar='today')
        self.assertEqual(s['period']['new_residents_in_current_profiles'],1)
        self.assertEqual(s['counts']['owners'],2)
    def test_confirmation_review_and_rolling_retention_are_separate(self):
        self.event('weapon');self.event('weapon_review');self.event('weapon',days=20);self.event('owner',days=20)
        s=self.snapshot(days=25,weapon_retention_days=15)
        self.assertEqual(s['period']['events_by_kind'],{'owner':1,'weapon':1,'weapon_review':1})
        self.assertIn('告警1次',answer_summary('weapons',s));self.assertIn('15天',answer_summary('weapons',s))
    def test_stranger_people_are_not_detection_count(self):
        self.event('stranger',stranger_id='s1');self.event('stranger',stranger_id='s1');self.event('unrecognized')
        s=self.snapshot(calendar='today')
        self.assertEqual(s['period']['stranger_people'],1);self.assertEqual(s['period']['unmerged_stranger_events'],1)
        self.assertIn('3次',answer_summary('strangers',s));self.assertIn('归并1人',answer_summary('strangers',s))
    def test_combined_stranger_and_suspicious_question_preserves_both_facts(self):
        self.event('stranger',stranger_id='s1')
        with self.connection() as db:db.execute('INSERT INTO strangers VALUES(?,?,?,?)',
            ('s1','已标记可疑',(self.now-timedelta(minutes=2)).isoformat(),(self.now-timedelta(minutes=1)).isoformat()))
        query='今天有多少陌生人和可疑人员';s=self.snapshot(calendar='today')
        self.assertEqual(query_intent(query),'security')
        answer=answer_summary('security',s);self.assertIn('陌生人1人',answer);self.assertIn('可疑人员1人',answer)
    def test_dialogue_period_counts_messages_not_people(self):
        with self.connection() as db:
            db.executemany('INSERT INTO dialog_history VALUES(?,?,?)',[
                ((self.now-timedelta(minutes=1)).isoformat(),'user','a'),
                ((self.now-timedelta(minutes=1)).isoformat(),'assistant','b'),
                ((self.now-timedelta(days=1)).isoformat(),'user','c')])
        s=self.snapshot(calendar='today');self.assertIn('消息2条',answer_summary('dialogues',s))
    def test_one_read_transaction_remains_consistent_across_concurrent_commit(self):
        connect=sqlite3.connect;fired=[]
        def traced(*args,**kwargs):
            db=connect(*args,**kwargs)
            def trace(sql):
                if sql=='SELECT COUNT(*) FROM owners' and not fired:
                    fired.append(True)
                    writer=connect(self.path)
                    try:
                        stamp=(self.now-timedelta(minutes=1)).isoformat()
                        writer.execute('INSERT INTO owners VALUES(?,?,?,?,?,?)',('new','private','',b'0'*512,stamp,stamp))
                        writer.execute('INSERT INTO events VALUES(?,?,?,?,?)',(stamp,'owner',None,'private',''))
                        writer.commit()
                    finally:writer.close()
            db.set_trace_callback(trace);return db
        with patch('app.services.backend_summary.sqlite3.connect',side_effect=traced):s=self.snapshot()
        self.assertTrue(fired);self.assertEqual((s['counts']['owners'],s['counts']['events']),(0,0))
        self.assertEqual(self.snapshot()['counts']['owners'],1)

class IntentTest(unittest.TestCase):
    def test_registration_variants_query_the_same_real_count(self):
        for text in ('目前登记用户数量多少','已经登记了几个人','现在注册用户有几个','一共有多少住户','现在人脸录入有几人','How many registered users are there?'):
            self.assertEqual(query_intent(text),'residents',text)
    def test_general_question_and_risk_handling_are_not_database_intents(self):
        for text in ('巡查发现异常应该怎么办','巡查发现刀具怎么办','如何登记用户','数据库是什么','中国有多少居民'):
            self.assertIsNone(query_intent(text),text)
    def test_period_followup_keeps_metric_but_requeries(self):
        self.assertEqual(query_intent('那今天呢','events'),'events')
        self.assertEqual(period_args('最近二十一天'),{'days':21})
        self.assertEqual(period_args('昨天呢'),{'calendar':'yesterday'})
    def test_background_data_routes_to_live_summary(self):
        for text,metric in (('总结后台数据','overview'),('今天武器告警几次','weapons'),('现在待复查有多少','reviews'),
            ('本地对话消息数量','dialogues'),('记录保留多久','retention')):
            self.assertEqual(query_intent(text),metric,text)

class ConversationRoutingTest(unittest.TestCase):
    def service(self):
        cfg=Config();cfg.tts.enabled=True
        app=types.SimpleNamespace(config=cfg,data=types.SimpleNamespace(backend_summary=MagicMock()),tts=MagicMock())
        service=ConversationService(app);return service,app
    def test_unavailable_database_is_not_called_empty_or_sent_to_cloud(self):
        service,app=self.service();app.data.backend_summary.side_effect=SummaryUnavailable('locked')
        service.client.stream=MagicMock(side_effect=AssertionError('must not guess private facts'))
        answer=service._backend_answer('现在登记用户有多少')
        self.assertIn('无法读取',answer);self.assertNotIn('登记0',answer);service.client.stream.assert_not_called()
    def test_count_answer_bypasses_model_even_when_api_route_is_selected(self):
        service,app=self.service();app.data.backend_summary.return_value={'counts':{'owners':1},'period':{'explicit':False,
            'events_by_kind':{},'requested_days':None,'label':'库内现有'},'events_by_kind':{}}
        service.client.prepare_asr=lambda:None;service.client.stream=MagicMock(side_effect=AssertionError('no API for live database'))
        service._complete=MagicMock();service.submit('现在登记用户有多少',route='api')
        thread=threading.Thread(target=service._work,daemon=True);thread.start()
        deadline=time.monotonic()+2
        while service._jobs.unfinished_tasks and time.monotonic()<deadline:time.sleep(.01)
        service._stop.set();thread.join(1)
        self.assertFalse(service._jobs.unfinished_tasks);service.client.stream.assert_not_called()
        self.assertIn('登记1名',service._complete.call_args.args[1]);self.assertEqual(service._complete.call_args.args[3],'本地实时数据')
