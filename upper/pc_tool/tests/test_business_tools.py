"""Exercise real tool protocol assembly with mock HTTP, never a real API/device."""
import csv,io,json,sqlite3,tempfile,threading,unittest
from contextlib import closing
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock,patch
from core.config import Config
from app.services.local_dialog import LocalAIClient
from app.services.business_queries import BusinessQueries
from app.services.attendance import AttendanceRepository
from app.services.business_tools import (BusinessToolAssistant,export_authorized,
    is_business_question,validate_request,grounded_speech)


class Response:
    headers={'Content-Type':'text/event-stream'}
    def __init__(self,deltas,finish='stop'):
        events=[{'choices':[{'delta':delta}]} for delta in deltas]
        events.append({'choices':[{'delta':{},'finish_reason':finish}]})
        self.buffer=io.BytesIO(b''.join(b'data: '+json.dumps(event).encode()+b'\n\n' for event in events)+b'data: [DONE]\n\n')
        self.closed=False
    def __enter__(self):return self
    def __exit__(self,*args):self.closed=True
    def readline(self,size):return self.buffer.readline(size)


def tool_response(params,call_id='call_1'):
    args=json.dumps(params,ensure_ascii=False)
    return Response([{'tool_calls':[{'index':0,'id':call_id,'type':'function','function':{'name':'query_business_data','arguments':args[:8]}}]},
        {'tool_calls':[{'index':0,'function':{'arguments':args[8:]}}]}],finish='tool_calls')


class BusinessToolTests(unittest.TestCase):
    def setUp(self):
        folder=tempfile.TemporaryDirectory();self.addCleanup(folder.cleanup)
        cfg=Config();cfg.base_dir=Path(folder.name);cfg.llm.api_enabled=True;cfg.llm.api_only=True
        cfg.llm.api_endpoint='https://api.example.test/chat/completions'
        self.client=LocalAIClient(cfg);self.client._api_key=lambda:'synthetic-unit-key'
        self.query=MagicMock(return_value={'status':'ok','summary':'数据库当前登记4名住户，按人员档案计数。',
            'details':{'counts':{'registered_residents':4}},'source':'live_sqlite_read_transaction',
            'read_at':'2026-11-27T12:00:00','request':{'intent':'residents'}})
        self.assistant=BusinessToolAssistant(self.client,self.query)

    def test_fragmented_sse_tool_round_is_replayed_then_publishes_one_grounded_answer(self):
        responses=[tool_response({'intent':'residents'}),Response([{'content':'数据库当前登记4名住户，按人员档案计数。'}])]
        spoken=[]
        with patch('app.services.business_tools.urllib.request.urlopen',side_effect=responses) as http:
            result=self.assistant.run('数据库登记多少人，请分析。',on_delta=spoken.append,context={'local_hint':'R','previous_request':{'intent':'residents'}})
        self.query.assert_called_once_with({'intent':'residents'},allow_export=False)
        self.assertEqual(spoken,[result['answer']]);self.assertEqual(result['metrics']['tool_calls'],1)
        self.assertEqual(self.client.last_source,'DeepSeek工具查询')
        body=json.loads(http.call_args_list[1].args[0].data)
        self.assertEqual(body['thinking'],{'type':'disabled'});self.assertEqual(body['tool_choice'],'auto')
        self.assertEqual(body['messages'][-1]['role'],'tool')
        self.assertEqual(body['messages'][-1]['tool_call_id'],'call_1')
        self.assertEqual(json.loads(body['messages'][-1]['content'])['source'],'live_sqlite_read_transaction')
        self.assertIsNone(self.client._reply_response)

    def test_count_hallucination_is_not_streamed_to_the_speaker(self):
        responses=[tool_response({'intent':'residents'}),Response([{'content':'现在有99名住户。'}])]
        spoken=[]
        with patch('app.services.business_tools.urllib.request.urlopen',side_effect=responses):
            result=self.assistant.run('查一下当前住户人数',on_delta=spoken.append)
        self.assertNotIn('99',str(spoken)+result['answer'])
        self.assertEqual(result['answer'],self.query.return_value['summary'])
        self.assertTrue(result['metrics']['grounding_fallback'])

    def test_same_digit_with_a_different_meaning_does_not_pass_grounding(self):
        answer,fallback=grounded_speech('今天有4名住户未到。',[self.query.return_value])
        self.assertTrue(fallback);self.assertNotIn('未到',answer)

    def test_missing_digits_cannot_hide_false_zero_or_health_claims(self):
        for candidate in ('目前没有登记住户。','没有任何数据。','系统正常，可以放心。',
                          '登记4名住户，现场一切正常。'):
            answer,fallback=grounded_speech(candidate,[self.query.return_value])
            self.assertTrue(fallback,candidate)
            self.assertEqual(answer,self.query.return_value['summary'])

    def test_no_attendance_session_cannot_be_rewritten_as_absence(self):
        self.query.return_value={'status':'no_data','summary':'一班今天没有考勤场次记录，不能认定缺勤。','details':{'counts':{'sessions':0}}}
        with patch('app.services.business_tools.urllib.request.urlopen',return_value=tool_response({'intent':'attendance','group':'一班'})) as http:
            result=self.assistant.run('帮我查一班今天谁没到')
        self.assertEqual(http.call_count,1);self.assertIn('不能认定缺勤',result['answer'])

    def test_tool_preface_is_not_spoken_and_private_reasoning_is_not_replayed(self):
        response=tool_response({'intent':'residents'})
        first=Response([{'reasoning_content':'private synthetic thought','content':'肯定有99人。'},
            {'tool_calls':[{'index':0,'id':'call_1','type':'function','function':{'name':'query_business_data','arguments':'{"intent":"residents"}'}}]}],finish='tool_calls')
        spoken=[]
        with patch('app.services.business_tools.urllib.request.urlopen',side_effect=[first,Response([{'content':'数据库当前登记4名住户，按人员档案计数。'}])]) as http:
            result=self.assistant.run('查询数据库人数',on_delta=spoken.append)
        payload=str(json.loads(http.call_args_list[1].args[0].data))
        self.assertNotIn('private synthetic thought',payload+str(spoken))
        self.assertNotIn('99',str(spoken));self.assertEqual(len(spoken),1)

    def test_model_cannot_export_without_an_explicit_original_user_request(self):
        with patch('app.services.business_tools.urllib.request.urlopen',return_value=tool_response({'intent':'attendance','group':'一班','export':True})):
            result=self.assistant.run('查一班今天考勤')
        self.query.assert_not_called();self.assertEqual(result['export_path'],'')
        self.assertTrue(result['metrics']['partial'])

    def test_negated_or_capability_export_requests_do_not_grant_permission(self):
        for text in ('查考勤不要导出','不用生成考勤报表','怎么导出考勤','能不能导出一班考勤','do not export attendance'):
            self.assertFalse(export_authorized(text),text)
        for text in ('帮我导出一班今天的考勤','查一班今天谁没到，和昨天比较，再导个表。'):
            self.assertTrue(export_authorized(text),text)

    def test_explicit_export_keeps_the_actual_path_out_of_voice_and_cloud_tool_context(self):
        self.query.return_value={'status':'ok','summary':'已导出1场考勤，共4条人员记录。文件：/root/private/export.csv',
            'details':{'export':{'path':'/root/private/export.csv','rows':4,'sessions':1}}}
        with patch('app.services.business_tools.urllib.request.urlopen',side_effect=[tool_response({'intent':'attendance','group':'一班','export':True}),Response([{'content':'已导出1场考勤，共4条人员记录。'}])]) as http:
            result=self.assistant.run('导出一班今天的考勤')
        self.query.assert_called_once_with({'intent':'attendance','group':'一班','export':True},allow_export=True)
        self.assertEqual(result['export_path'],'/root/private/export.csv')
        self.assertNotIn('/root',result['answer'])
        body=json.loads(http.call_args_list[1].args[0].data)
        # Summary text is also scrubbed, not just dictionary path keys.
        self.assertNotIn('/root/private',body['messages'][-1]['content'])

    def test_duplicate_export_requests_in_one_round_create_only_one_file(self):
        calls=[]
        for index in range(2):calls.append({'index':index,'id':'call_'+str(index),'function':{'name':'query_business_data','arguments':'{"intent":"attendance","export":true}'}})
        self.query.return_value={'status':'ok','summary':'已导出1场考勤，共4条人员记录。','details':{'export':{'path':'/root/x.csv'}}}
        with patch('app.services.business_tools.urllib.request.urlopen',side_effect=[Response([{'tool_calls':calls}],finish='tool_calls'),Response([{'content':'已导出1场考勤，共4条人员记录。'}])]):
            result=self.assistant.run('导出全部分组今天的考勤')
        self.assertEqual(self.query.call_count,1);self.assertEqual(result['metrics']['tool_calls'],2)

    def test_arbitrary_sql_tools_and_unrecognised_fields_are_never_executed(self):
        response=Response([{'tool_calls':[{'index':0,'id':'bad','function':{'name':'run_sql','arguments':'{"sql":"DELETE FROM owners"}'}}]}],finish='tool_calls')
        with patch('app.services.business_tools.urllib.request.urlopen',return_value=response):
            result=self.assistant.run('查数据库人数')
        self.query.assert_not_called();self.assertTrue(result['metrics']['partial'])
        for request in ({'intent':'residents','sql':'SELECT * FROM owners'},
            {'intent':'residents','path':'/etc/shadow'},{'intent':'attendance','export':'true'},
            {'intent':'recognitions','start':'2026-11-27','end':'2026-10-27'},
            {'intent':'recognitions','days':True},{'intent':'recognitions','calendar':'all_history'}):
            with self.assertRaises(ValueError):validate_request(request)

    def test_limit_is_checked_before_any_callback_in_a_batch(self):
        responses=[Response([{'tool_calls':[{'index':0,'id':'first','function':{'name':'query_business_data','arguments':'{"intent":"residents"}'}},
            {'index':1,'id':'second','function':{'name':'query_business_data','arguments':'{"intent":"groups"}'}}]}],finish='tool_calls')]
        assistant=BusinessToolAssistant(self.client,self.query,max_calls=1)
        with patch('app.services.business_tools.urllib.request.urlopen',side_effect=responses):result=assistant.run('查住户与分组')
        self.query.assert_not_called();self.assertTrue(result['metrics']['partial'])

    def test_query_failure_is_not_zero_and_does_not_leak_exception_details(self):
        self.query.side_effect=RuntimeError('private connection details')
        with patch('app.services.business_tools.urllib.request.urlopen',return_value=tool_response({'intent':'residents'})):
            result=self.assistant.run('查住户人数')
        self.assertIn('不能把读取失败当作零人',result['answer'])
        self.assertNotIn('private connection',str(result))

    def test_missing_tool_call_cannot_fabricate_live_results(self):
        with patch('app.services.business_tools.urllib.request.urlopen',return_value=Response([{'content':'今天有99人缺勤。'}])):
            result=self.assistant.run('今天谁缺勤')
        self.query.assert_not_called();self.assertNotIn('99',result['answer'])

    def test_cancel_uses_existing_client_network_slot_and_cannot_invoke_a_tool(self):
        response=tool_response({'intent':'residents'});connection=MagicMock()
        response.fp=type('FP',(),{'raw':type('Raw',(),{'_sock':connection})()})()
        stop=threading.Event();original=response.readline
        def read(size):
            self.assertIs(self.client._reply_response,response)
            self.client.cancel_request();stop.set();return original(size)
        response.readline=read
        with patch('app.services.business_tools.urllib.request.urlopen',return_value=response):
            result=self.assistant.run('查住户人数',cancelled=stop.is_set)
        self.assertTrue(result['cancelled']);self.assertEqual(result['answer'],'')
        self.query.assert_not_called();connection.shutdown.assert_called_once()
        self.assertIsNone(self.client._reply_response)

    def test_business_router_does_not_capture_general_advice_or_ordinary_chat(self):
        for text in ('你好','我今天很累','如何设计考勤系统','怎样改善人脸识别准确率'):
            self.assertFalse(is_business_question(text),text)
        for text in ('查一班今天谁没到，和昨天比一下','刚才那个人出现过几次','查询最近3天陌生人记录'):
            self.assertTrue(is_business_question(text),text)
        self.assertTrue(is_business_question('那昨天呢',has_context=True))

    def test_real_queries_compare_and_export_a_filtered_roster_in_one_tool_call(self):
        """Use a real isolated SQLite DB and existing CSV exporter, not a mock result."""
        path=self.client.config.root_dir()/'business.db'
        with closing(sqlite3.connect(path)) as db,db:
            db.executescript('''CREATE TABLE owners(owner_id TEXT PRIMARY KEY,name TEXT);
                CREATE TABLE events(event_time TEXT,kind TEXT,owner_id TEXT,name TEXT,stranger_id TEXT);
                CREATE TABLE strangers(stranger_id TEXT PRIMARY KEY,created_at TEXT,last_seen TEXT);''')
            db.executemany('INSERT INTO owners VALUES(?,?)',[('a','测试甲'),('b','测试乙')])
        repo=AttendanceRepository(path,path.parent/'exports')
        repo.save_group('一班','班级','','g1',('a','b'))
        with closing(sqlite3.connect(path)) as db,db:
            for sid,day,seen in (('today','2026-11-27',('a',)),('yesterday','2026-11-26',('a','b'))):
                db.execute('INSERT INTO attendance_sessions VALUES(?,?,?,?,?,?,?,?,?,?)',
                    (sid,'g1','一班','班级','','课程考勤',day+'T08:00:00',day+'T09:00:00','closed',0))
                db.executemany('INSERT INTO attendance_roster VALUES(?,?,?)',[(sid,'a','测试甲'),(sid,'b','测试乙')])
                db.executemany('INSERT INTO attendance_marks VALUES(?,?,?,?)',[(sid,oid,day+'T08:10:00',.8) for oid in seen])
        engine=BusinessQueries(path,repo,clock=lambda:datetime(2026,11,27,15,30))
        repo.confirm_absence('today','b','隔离样本，非真实考勤')
        request={'intent':'attendance','group':'一班','start':'2026-11-27','end':'2026-11-27',
            'compare_start':'2026-11-26','compare_end':'2026-11-26','list_status':'missing','export':True}
        assistant=BusinessToolAssistant(self.client,engine.query);spoken=[]
        with patch('app.services.business_tools.urllib.request.urlopen',side_effect=[tool_response(request),
            Response([{'content':'今天没有人缺勤，所有人员均已到齐。'}])]):
            result=assistant.run('查一班今天谁没到，和昨天比较，再导个表。',on_delta=spoken.append,
                context={'current_request':request,'previous_request':{},'local_hint':'C'})
        actual=result['results'][0]
        self.assertEqual(actual['status'],'ok');self.assertEqual(actual['details']['counts']['confirmed_absent'],1)
        self.assertEqual(actual['details']['comparison']['difference']['confirmed_absent'],1)
        self.assertTrue(actual['details']['export']['comparison_included'])
        self.assertEqual(actual['details']['export']['rows'],1)
        self.assertTrue(Path(result['export_path']).is_file())
        with Path(result['export_path']).open(encoding='utf-8-sig',newline='') as f:rows=list(csv.reader(f))
        self.assertEqual(len(rows),2);self.assertIn('测试乙',rows[1])
        self.assertNotIn('测试甲',str(rows[1]));self.assertNotIn('均已到齐',str(spoken))
        self.assertIn('确认未到增加1人次',result['answer']);self.assertNotIn('/exports/',result['answer'])

    def test_missing_comparison_data_cannot_be_rewritten_as_an_improvement(self):
        result={'status':'ok','summary':'今天已到1人次；比较期没有考勤场次，不能判断缺勤。',
            'details':{'comparison':{'status':'no_data','summary':'没有考勤场次，不能认定缺勤。'}}}
        answer,fallback=grounded_speech('今天的考勤明显比昨天更好。',[result])
        self.assertTrue(fallback);self.assertIn('没有考勤场次',answer)

    def test_session_selector_schema_is_bounded_and_preserves_real_ids(self):
        request={'intent':'attendance','group_id':'g','session_id':'now','compare_session_id':'previous',
            'compare_session_scope':'previous','list_status':'pending'}
        self.assertEqual(validate_request(request),request)
        for invalid in ({'intent':'attendance','session_scope':'raw_sql'},
                        {'intent':'attendance','compare_session_scope':'all'},
                        {'intent':'recognitions','session_scope':'current'}):
            with self.assertRaises(ValueError):validate_request(invalid)

    def test_raw_api_timing_is_separate_from_verified_answer_and_not_replayed_in_payload(self):
        responses=[tool_response({'intent':'residents'}),Response([{'content':'数据库当前登记4名住户，按人员档案计数。'}])]
        self.query.return_value.update(business_read_ms=2.5,export_ms=None)
        with patch('app.services.business_tools.urllib.request.urlopen',side_effect=responses) as http:
            result=self.assistant.run('分析登记住户人数')
        metrics=result['metrics']
        self.assertIsNotNone(metrics['api_first_event_seconds'])
        self.assertIsNotNone(metrics['api_first_content_seconds'])
        self.assertEqual(len(metrics['api_rounds']),2)
        self.assertEqual(metrics['business_read_ms'],2.5)
        self.assertLessEqual(metrics['api_first_event_seconds'],metrics['first_content_seconds']+.001)
        self.assertNotIn('_timing',json.dumps(json.loads(http.call_args_list[1].args[0].data)))

    def constrained_run(self,params,trusted,text='查询一班2026-11-27未签到，与2026-11-26比较并导出'):
        responses=[tool_response(params),Response([{'content':self.query.return_value['summary']}])]
        with patch('app.services.business_tools.urllib.request.urlopen',side_effect=responses) as http:
            result=self.assistant.run(text,context={'current_request':trusted})
        self.constrained_http_calls=http.call_args_list
        return result

    def test_explicit_historical_dates_cannot_be_hijacked_by_a_current_session_selector(self):
        trusted={'intent':'attendance','group':'一班','group_id':'g1',
            'start':'2026-11-27','end':'2026-11-27','compare_start':'2026-11-26',
            'compare_end':'2026-11-26','list_status':'missing','export':True}
        wrong={'intent':'attendance','calendar':'today','session_scope':'current',
            'group':'二班','group_id':'g2','list_status':'all','export':False}
        result=self.constrained_run(wrong,trusted)
        self.query.assert_called_once_with(trusted,allow_export=True)
        metrics=result['metrics']
        self.assertEqual(metrics['parameter_constraint_corrections'],1)
        fields=metrics['parameter_constraints'][0]['corrected_fields']
        for field in ('session_scope','calendar','group_id','list_status','export','start','compare_start'):
            self.assertIn(field,fields)
        self.assertEqual(metrics['tool_calls'],1)
        payload=json.loads(self.constrained_http_calls[1].args[0].data)
        call=next(message for message in payload['messages'] if message.get('tool_calls'))['tool_calls'][0]
        self.assertEqual(json.loads(call['function']['arguments']),trusted)

    def test_missing_roster_cannot_be_broadened_to_all_by_same_intent_tool(self):
        trusted={'intent':'attendance','start':'2026-11-27','end':'2026-11-27',
            'group':'一班','list_status':'missing'}
        wrong=dict(trusted,list_status='all')
        result=self.constrained_run(wrong,trusted,text='查一班2026-11-27未签到名单')
        self.query.assert_called_once_with(trusted,allow_export=False)
        self.assertEqual(result['metrics']['parameter_constraints'][0]['corrected_fields'],['list_status'])

    def test_frozen_primary_and_comparison_session_ids_survive_model_scope_changes(self):
        trusted={'intent':'attendance','group_id':'g1','session_id':'frozen-current',
            'compare_session_id':'frozen-previous','start':'2026-11-27','end':'2026-11-27',
            'compare_start':'2026-11-27','compare_end':'2026-11-27','list_status':'pending','export':True}
        wrong={'intent':'attendance','group_id':'g1','session_id':'newest',
            'session_scope':'current','compare_session_scope':'previous','list_status':'all'}
        result=self.constrained_run(wrong,trusted,text='分析本场与上一场待确认名单，并导出')
        self.query.assert_called_once_with(trusted,allow_export=True)
        self.assertEqual(result['metrics']['parameter_constraint_corrections'],1)

    def test_other_intent_in_a_real_combined_question_keeps_its_own_query_parameters(self):
        trusted={'intent':'attendance','group_id':'g1','start':'2026-11-27','end':'2026-11-27','list_status':'missing'}
        stranger={'intent':'strangers','days':3}
        result=self.constrained_run(stranger,trusted,text='查一班未到名单，再查最近三天陌生人事件')
        self.query.assert_called_once_with(stranger,allow_export=False)
        self.assertEqual(result['metrics']['parameter_constraint_corrections'],0)

    def test_malformed_same_intent_program_constraint_fails_before_query_execution(self):
        trusted={'intent':'attendance','start':'2026-11-27','end':'2026-11-27','sql':'invalid program constraint'}
        result=self.constrained_run({'intent':'attendance','calendar':'today'},trusted)
        self.query.assert_not_called()
        self.assertTrue(result['metrics']['partial'])

    def test_combined_intents_execute_both_calls_without_attendance_constraints_leaking(self):
        trusted={'intent':'attendance','group':'一班','start':'2026-11-27','end':'2026-11-27','list_status':'missing'}
        params=[{'intent':'attendance','session_scope':'current','list_status':'all'},{'intent':'strangers','days':3}]
        calls=[{'index':i,'id':'combined_'+str(i),'type':'function',
            'function':{'name':'query_business_data','arguments':json.dumps(value)}} for i,value in enumerate(params)]
        replies=[Response([{'tool_calls':calls}],finish='tool_calls'),Response([{'content':self.query.return_value['summary']}])]
        with patch('app.services.business_tools.urllib.request.urlopen',side_effect=replies):
            result=self.assistant.run('查一班未签到，再查最近三天陌生人事件',context={'current_request':trusted})
        actual=[call.args[0] for call in self.query.call_args_list]
        self.assertEqual(actual,[trusted,params[1]])
        self.assertEqual(result['metrics']['tool_calls'],2)
        self.assertEqual(result['metrics']['parameter_constraint_corrections'],1)


if __name__=='__main__':unittest.main()
