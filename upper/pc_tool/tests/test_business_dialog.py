from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
import json,sqlite3,tempfile,threading,time,unittest
from core.config import Config
from app.services.business_dialog import BusinessDialog
from app.services.local_dialog import LocalAIClient,ConversationService
from app.services.qwen_preprocess import QwenPreprocessor
from app.services.attendance import AttendanceRepository


class BusinessDialogTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.cfg=Config();self.cfg.base_dir=Path(self.temp.name);self.cfg.llm.business_tools_enabled=True
        self.cfg.llm.api_only=True;self.cfg.tts.enabled=False
        self.path=Path(self.temp.name)/'data.db'
        db=sqlite3.connect(self.path)
        try:
            db.executescript('CREATE TABLE owners(owner_id TEXT PRIMARY KEY,name TEXT); CREATE TABLE events(event_time TEXT,kind TEXT,owner_id TEXT,name TEXT,stranger_id TEXT); CREATE TABLE strangers(stranger_id TEXT,created_at TEXT,last_seen TEXT);')
            db.execute("INSERT INTO owners VALUES('a','测试甲')");db.commit()
        finally:db.close()
        repo=AttendanceRepository(self.path,Path(self.temp.name)/'exports')
        self.app=SimpleNamespace(config=self.cfg,data=SimpleNamespace(store=SimpleNamespace(path=self.path),record_dialog=Mock()),
            attendance=SimpleNamespace(repository=repo),tts=SimpleNamespace(stop=lambda:None),log=Mock())
        self.client=LocalAIClient(self.cfg);self.dialog=BusinessDialog(self.app,self.client)
    def test_fast_queries_and_missing_sessions_never_call_cloud(self):
        self.dialog.tools.run=Mock(side_effect=AssertionError('fast query'))
        result=self.dialog.handle('今天有多少人刷脸进门？')
        self.assertEqual(result['metrics']['backend'],'data');self.assertIn('识别事件',result['answer'])
        result=self.dialog.handle('现在还有多少人没到？')
        self.assertIn('分组',result['answer']);self.assertNotIn('共1位',result['answer'])
        self.dialog.tools.run.assert_not_called()
    def test_followup_date_preserves_person_and_clearing_context_revokes_it(self):
        a=self.dialog.handle('今天早上测试甲来过没有？')
        b=self.dialog.handle('那昨天呢')
        self.assertEqual(a['details']['request']['person_id'],b['details']['request']['person_id'])
        self.assertNotEqual(a['details']['period']['start'],b['details']['period']['start'])
        self.dialog.reset();self.assertIsNone(self.dialog.previous)
    def test_local_hint_is_nonblocking_and_not_a_query_authority(self):
        hint=Mock();hint.submit.return_value={'label':'C'};hint.hint.return_value={'label':'C'}
        self.dialog.preprocessor=hint
        result=self.dialog.handle('今天识别到多少陌生人？')
        self.assertEqual(result['details']['request']['intent'],'strangers');hint.submit.assert_called_once()
    def test_plain_chat_does_not_start_local_preprocessing(self):
        self.dialog.preprocessor=Mock()
        self.assertIsNone(self.dialog.handle('我今天有点累，陪我聊聊'))
        self.assertIsNone(self.dialog.handle('今天上班很累，安慰我一下'))
        self.assertIsNone(self.dialog.handle('如何设计一个考勤系统？'))
        self.dialog.preprocessor.submit.assert_not_called()
        self.dialog.handle('今天识别到多少陌生人？')
        self.dialog.preprocessor.reset_mock()
        self.assertIsNone(self.dialog.handle('今天上班很累，安慰我一下'))
        self.dialog.preprocessor.submit.assert_not_called()
    def test_ui_worker_exposes_structured_details_and_uses_correct_pipeline(self):
        service=ConversationService(self.app);service.client.prepare_asr=lambda:None
        service.client.stream=Mock(side_effect=AssertionError('no generic model'))
        self.assertTrue(service.submit('昨天识别到多少陌生人？'))
        worker=threading.Thread(target=service._work,daemon=True);worker.start()
        end=time.monotonic()+2
        while service._jobs.unfinished_tasks and time.monotonic()<end:time.sleep(.01)
        service._stop.set();worker.join(1)
        self.assertFalse(service._jobs.unfinished_tasks)
        self.assertEqual(service.snapshot()['business_details']['request']['intent'],'strangers')
        self.assertEqual(service.client.last_metrics['backend'],'data')
    def test_qwen_cache_hit_never_waits_for_a_network_request(self):
        pre=QwenPreprocessor(self.cfg);pre._cache['查询']={'label':'B','seconds':3.}
        pre._classify=Mock(side_effect=AssertionError('cache must not decode'))
        value=pre.submit('查询');self.assertEqual(value['label'],'B');self.assertTrue(value['cached'])
        pre._classify.assert_not_called()

    def test_query_evidence_reports_real_local_route_and_successful_export_only(self):
        result=self.dialog.handle('今天有多少人刷脸进门？')
        evidence=result['details']['query_evidence'][0]
        self.assertEqual(evidence['question'],'今天有多少人刷脸进门？')
        self.assertEqual(evidence['route'],'本地业务数据')
        self.assertFalse(evidence['export']['ready'])
        self.assertIn('识别事件',evidence['conditions']['intent'])
        self.assertIsNotNone(result['metrics']['route_parse_ms'])
        self.assertIsNotNone(result['metrics']['business_read_ms'])

    def test_clear_session_comparison_and_export_do_not_require_cloud(self):
        repo=self.app.attendance.repository
        repo.save_group('演示班','班级','','g',('a',))
        with repo.connect() as db:
            for sid,start,status in [('prev','2026-11-27T08:00:00','closed'),('current','2026-11-27T10:00:00','open')]:
                db.execute('INSERT INTO attendance_sessions VALUES(?,?,?,?,?,?,?,?,?,?)',(sid,'g','演示班','班级','',sid,start,None,status,0))
                db.execute('INSERT INTO attendance_roster VALUES(?,?,?)',(sid,'a','测试甲'))
        self.dialog.tools.run=Mock(side_effect=AssertionError('deterministic session flow'))
        first=self.dialog.handle('演示班这场还有谁没签到？')
        self.assertEqual(first['details']['request']['session_id'],'current')
        second=self.dialog.handle('和上一场相比呢？')
        self.assertEqual(second['details']['request']['compare_session_id'],'prev')
        third=self.dialog.handle('把名单导出来')
        self.assertTrue(Path(third['export_path']).is_file())
        self.assertTrue(third['details']['query_evidence'][0]['export']['ready'])
        self.assertEqual(third['details']['details']['export']['rows'],2)
        self.dialog.tools.run.assert_not_called()

    def test_failed_new_query_revokes_older_roster_export_context(self):
        self.dialog.handle('今天识别到多少陌生人？')
        result=self.dialog.handle('查询不存在班这场谁没签到')
        self.assertEqual(result['details']['status'],'needs_clarification')
        self.assertIsNone(self.dialog.previous)
        export=self.dialog.handle('把名单导出来')
        self.assertEqual(export['source'],'业务澄清')
        self.assertNotIn('export_path',export)

    def test_date_aggregate_cannot_be_silently_replaced_by_current_session_comparison(self):
        self.dialog.handle('现在还有多少人没到？')
        # An aggregate request may represent multiple sessions. Its follow-up
        # must ask for an anchor instead of guessing the latest/open session.
        self.dialog.previous={'intent':'attendance','group':'演示班','start':'2026-11-27','end':'2026-11-27'}
        self.dialog.previous_at=time.monotonic()
        result=self.dialog.handle('和上一场相比呢')
        self.assertEqual(result['source'],'业务澄清')
        self.assertIn('选择单个场次',result['answer'])

    def test_api_failure_preserves_safe_local_business_query_without_fake_tool_success(self):
        self.client.api_ready=Mock(return_value=True)
        self.dialog.tools.run=Mock(return_value={'answer':'工具查询失败','results':[],
            'metrics':{'backend':'api_tools','tool_calls':0,'partial':True}})
        # Current resident catalog is nonempty, so the precheck can run and a
        # real API failure may occur afterwards. Fallback must read local data.
        result=self.dialog.handle('请分析当前登记多少住户')
        self.assertEqual(result['source'],'本地业务数据')
        self.assertIn('登记1名',result['answer'])
        self.assertTrue(result['metrics']['analysis_unavailable'])
        self.assertEqual(result['details']['query_evidence'][0]['route'],'本地业务数据')
        self.assertFalse(result['details']['query_evidence'][0]['export']['ready'])


if __name__=='__main__':unittest.main()
