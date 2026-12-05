"""Local-first escalation uses fake transports only; no cloud or hardware calls."""
from pathlib import Path
import tempfile
import threading
import time
import unittest
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from core.config import Config
from app.services.dialog_routing import preferred_backend
from app.services.local_dialog import LocalAIClient, ConversationService
from app.services.conversation_policy import (CONSTRAINT_TEMPLATE, bounded_local_history,
                                               compact_local_rules)


class LocalFirstIntentTest(unittest.TestCase):
    def test_ordinary_questions_and_long_utterances_remain_local(self):
        for text in ('为什么今天下雨', '分析一下这个问题', 'DeepSeek是什么', '你觉得DeepSeek的回答怎么样',
                     '今天我有很多事情想和你聊聊，先聊工作再聊生活，帮我听听我的想法。',
                     'Why is the sky blue?', '不要用DeepSeek，详细分析这个方案'):
            with self.subTest(text=text):self.assertEqual(preferred_backend(text),'local')

    def test_cloud_requires_a_deliberate_request_or_deeper_analysis(self):
        for text in ('请用DeepSeek回答这个问题', '切换到云端模型分析',
                     '请深入分析这个方案', '帮我详细比较两个方案',
                     'Please use DeepSeek for this question', 'Please analyze in detail'):
            with self.subTest(text=text):self.assertEqual(preferred_backend(text),'api')

    def test_manual_routes_take_priority_over_intent(self):
        self.assertEqual(preferred_backend('请用DeepSeek回答','local'),'local')
        self.assertEqual(preferred_backend('今天天气怎样','api'),'api')


class LocalFirstClientTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.cfg=Config();self.cfg.base_dir=Path(self.tmp.name)
        self.cfg.llm.api_enabled=True;self.cfg.llm.api_fallback_local=True
        self.cfg.llm.local_fallback_api=True;self.cfg.llm.local_timeout_seconds=12.
        self.cfg.llm.endpoint='http://127.0.0.1:8080/local/chat/completions'
        self.cfg.llm.api_endpoint='https://api.example.test/cloud/chat/completions'
        self.client=LocalAIClient(self.cfg)
        self.client._api_key=lambda:'synthetic-test-key'
        self.calls=[]

    def transport(self,request,timeout,publish,stopped,*args):
        self.calls.append((request,timeout))
        return '可以慢慢说。'

    def test_legacy_auto_api_flag_does_not_send_every_question_to_cloud(self):
        self.cfg.llm.auto_api_questions=True
        with patch.object(self.client,'_read_reply',side_effect=self.transport):
            self.assertEqual(self.client.stream('为什么会下雨'),'可以慢慢说。')
        request,timeout=self.calls[0]
        self.assertEqual(len(self.calls),1);self.assertIn('/local/',request.full_url)
        self.assertIsNone(request.get_header('Authorization'));self.assertEqual(timeout,12.)

    def test_missing_cloud_configuration_never_blocks_normal_local_reply(self):
        self.client._api_key=lambda:'';self.cfg.llm.api_fallback_local=False
        with patch.object(self.client,'_read_reply',side_effect=self.transport):
            self.assertEqual(self.client.stream('今天有点累'),'可以慢慢说。')
        self.assertEqual(len(self.calls),1);self.assertEqual(self.client.last_source,'本地模型')

    def test_local_timeout_upgrades_once_before_output_and_saves_one_answer(self):
        backends=[]
        def reply(request,timeout,publish,stopped,*args):
            self.calls.append((request,timeout))
            if '/local/' in request.full_url:raise TimeoutError('synthetic local timeout')
            return '我们可以先把事情分清楚。'
        with patch.object(self.client,'_read_reply',side_effect=reply):
            result=self.client.stream('今天有点累',on_backend=backends.append)
        self.assertEqual(result,'我们可以先把事情分清楚。')
        self.assertEqual(backends,['local','api']);self.assertEqual(len(self.calls),2)
        self.assertEqual(self.calls[0][1],12.);self.assertEqual(self.calls[1][1],self.cfg.llm.api_timeout)
        self.assertIsNone(self.calls[0][0].get_header('Authorization'))
        self.assertEqual(self.calls[1][0].get_header('Authorization'),'Bearer synthetic-test-key')
        self.assertTrue(self.client.last_metrics['upgraded_to_api'])
        self.assertEqual(len(self.client.history),2)
        self.assertNotIn('synthetic-test-key',str(self.client.history)+self.client.last_note)

    def test_forced_local_never_upgrades_even_when_cloud_is_available(self):
        with patch.object(self.client,'_read_reply',side_effect=TimeoutError('offline')) as call:
            with self.assertRaisesRegex(RuntimeError,'本地模型'):
                self.client.stream('请用DeepSeek回答',route='local')
        self.assertEqual(call.call_count,1);self.assertFalse(self.client.history)

    def test_upgrade_can_be_disabled_independently_of_manual_cloud(self):
        self.cfg.llm.local_fallback_api=False
        with patch.object(self.client,'_read_reply',side_effect=TimeoutError('offline')) as call:
            with self.assertRaises(RuntimeError):self.client.stream('今天有点累')
        self.assertEqual(call.call_count,1)
        with patch.object(self.client,'_read_reply',side_effect=self.transport):
            self.client.stream('今天有点累',route='api')
        self.assertIn('/cloud/',self.calls[-1][0].full_url)

    def test_user_request_to_stay_offline_also_blocks_failure_upgrade(self):
        with patch.object(self.client,'_read_reply',side_effect=TimeoutError('offline')) as call:
            with self.assertRaises(RuntimeError):
                self.client.stream('请只在本地回答，今天有点累')
        self.assertEqual(call.call_count,1);self.assertFalse(self.client.history)

    def test_partial_local_reply_never_replays_a_second_cloud_answer(self):
        shown=[]
        def reply(request,timeout,publish,stopped,*args):
            publish('我先听你说。')
            raise OSError('synthetic stream loss')
        with patch.object(self.client,'_read_reply',side_effect=reply) as call:
            with self.assertRaisesRegex(RuntimeError,'尚未完整'):
                self.client.stream('今天有点累',on_delta=shown.append)
        self.assertEqual(call.call_count,1);self.assertEqual(shown,['我先听你说。'])
        self.assertFalse(self.client.history)

    def test_cancellation_after_local_failure_never_launches_cloud(self):
        cancelled=threading.Event()
        def reply(*args):
            cancelled.set();raise OSError('cancelled transport')
        with patch.object(self.client,'_read_reply',side_effect=reply) as call:
            self.assertEqual(self.client.stream('今天有点累',stopped=cancelled.is_set),'')
        self.assertEqual(call.call_count,1);self.assertFalse(self.client.history)

    def test_camera_frame_cannot_leak_to_cloud_when_local_fails(self):
        self.cfg.llm.api_allow_images=False
        with patch.object(self.client,'_read_reply',side_effect=TimeoutError('offline')) as call:
            with self.assertRaises(RuntimeError):self.client.stream('请看当前画面',image='synthetic-image')
        self.assertEqual(call.call_count,1)
        self.assertIn('/local/',call.call_args.args[0].full_url)

    def test_cloud_image_upgrade_requires_explicit_image_permission(self):
        self.cfg.llm.api_allow_images=True
        def reply(request,timeout,publish,stopped,*args):
            self.calls.append((request,timeout))
            if '/local/' in request.full_url:raise TimeoutError('offline')
            return '画面需要进一步确认。'
        with patch.object(self.client,'_read_reply',side_effect=reply):
            self.client.stream('请看当前画面',image='synthetic-image')
        self.assertEqual(len(self.calls),2);self.assertIn('/cloud/',self.calls[-1][0].full_url)
        self.assertNotIn('synthetic-image',str(self.client.history))

    def test_empty_local_answer_is_failure_not_an_empty_success(self):
        with patch.object(self.client,'_read_reply',side_effect=['','云端回答。']) as call:
            self.assertEqual(self.client.stream('今天有点累'),'云端回答。')
        self.assertEqual(call.call_count,2);self.assertEqual(len(self.client.history),2)


class LocalFirstServiceTest(unittest.TestCase):
    def run_job(self,service,text,route=None):
        self.assertTrue(service.submit(text,route=route))
        worker=threading.Thread(target=service._work,daemon=True);worker.start()
        deadline=time.monotonic()+3
        while service._jobs.unfinished_tasks and time.monotonic()<deadline:time.sleep(.01)
        service._stop.set();worker.join(1)
        self.assertFalse(service._jobs.unfinished_tasks)

    def test_service_uses_local_even_with_old_auto_api_flag_and_missing_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg=Config();cfg.base_dir=Path(tmp);cfg.llm.auto_api_questions=True
            app=SimpleNamespace(config=cfg,tts=MagicMock(),data=MagicMock(),log=lambda _:None)
            service=ConversationService(app);service.client.prepare_asr=lambda:None
            service.client.api_status=lambda:(False,'missing test key')
            service._backend_answer=lambda _:'';service._security_answer=lambda _:''
            service.client.stream=MagicMock(return_value='可以慢慢说。')
            self.run_job(service,'今天有点累')
            self.assertEqual(service.client.stream.call_args.kwargs['route'],'auto')
            self.assertEqual(service.snapshot()['answer'],'可以慢慢说。')
            app.tts.enqueue.assert_called_once_with('可以慢慢说。')


class CompactLocalPromptTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.cfg=Config();self.cfg.base_dir=Path(self.tmp.name)
        self.cfg.llm.api_enabled=True;self.cfg.llm.api_fallback_local=False
        self.cfg.llm.system_prompt=' 自定义系统提示：你叫小杨，按用户语言回答。\n不得编造事实。 '
        # Explicit legacy budgets keep this test about configurable limits;
        # deployment defaults now enable thinking and carry a longer context.
        self.cfg.llm.local_thinking=False
        self.cfg.llm.local_max_chars=20;self.cfg.llm.local_max_tokens=32
        self.cfg.llm.local_max_sentences=1
        self.cfg.llm.local_history_turns=1;self.cfg.llm.local_history_max_chars=64
        self.client=LocalAIClient(self.cfg);self.client._api_key=lambda:'synthetic-test-key'
        self.requests=[]

    def transport(self,request,timeout,*args):
        self.requests.append(json.loads(request.data))
        return '可以慢慢说。'

    def test_local_prompt_keeps_custom_system_and_essential_facts_without_cloud_rules(self):
        with patch.object(self.client,'_read_reply',side_effect=self.transport):
            self.client.stream('今天有点累',route='local')
        payload=self.requests[-1];system=payload['messages'][0]['content']
        self.assertTrue(system.startswith(self.cfg.llm.system_prompt+'\n'))
        self.assertIn('无图不称看见',system);self.assertIn('动作以回包为准',system)
        self.assertIn('未知说不确定',system);self.assertIn('20字内1句',system)
        self.assertNotIn('本次最多',system);self.assertNotIn('【输出规则',system)
        self.assertLess(len(system)-len(self.cfg.llm.system_prompt),90)
        self.assertEqual(payload['max_tokens'],32)
        self.assertEqual(self.client.last_metrics['local_system_chars'],len(system))

    def test_local_hardware_facts_and_exact_context_survive_prompt_shortening(self):
        context='{"pan_us":0,"tilt_us":0,"open_loop":true}'
        with patch.object(self.client,'_read_reply',side_effect=self.transport):
            self.client.stream('云台的指令角度是不是实测角度',route='local',context=context)
        system=self.requests[-1]['messages'][0]['content']
        self.assertIn('无角度回传',system);self.assertIn('手动不改PWM',system)
        self.assertIn('指令角度非实测',system);self.assertIn(context,system)

    def test_local_keeps_one_bounded_turn_without_destroying_cloud_history(self):
        original=[{'role':role,'content':str(i)+'字'*100}
                  for i in range(3) for role in ('user','assistant')]
        self.client.history=[dict(item) for item in original]
        current='当前问题不可被历史预算截断。'
        with patch.object(self.client,'_read_reply',side_effect=self.transport):
            self.client.stream(current,route='local')
        messages=self.requests[-1]['messages'];history=messages[1:-1]
        self.assertEqual([x['role'] for x in history],['user','assistant'])
        self.assertLessEqual(sum(len(x['content']) for x in history),64)
        self.assertTrue(all(x['content'].startswith('2') for x in history))
        self.assertEqual(messages[-1]['content'],current)
        self.assertEqual(self.client.history[:-2],original)
        self.assertEqual(self.client.last_metrics['local_history_messages'],2)

    def test_history_and_local_output_budgets_can_be_configured_independently(self):
        self.cfg.llm.local_history_turns=0;self.cfg.llm.local_history_max_chars=0
        self.cfg.llm.local_max_chars=16;self.cfg.llm.local_max_tokens=24
        self.client.history=[{'role':'user','content':'old'},{'role':'assistant','content':'old answer'}]
        with patch.object(self.client,'_read_reply',side_effect=self.transport):
            self.client.stream('今天有点累',route='local')
        payload=self.requests[-1]
        self.assertEqual(len(payload['messages']),2)
        self.assertEqual(payload['max_tokens'],24)
        self.assertIn('16字内1句',payload['messages'][0]['content'])

    def test_cloud_keeps_full_rules_six_messages_and_its_separate_token_budget(self):
        original=[{'role':role,'content':str(i)+'字'*100}
                  for i in range(3) for role in ('user','assistant')]
        self.client.history=[dict(item) for item in original]
        self.cfg.llm.local_history_turns=0;self.cfg.llm.local_max_tokens=8
        with patch.object(self.client,'_read_reply',side_effect=self.transport):
            self.client.stream('请深入分析这个问题',route='api')
        payload=self.requests[-1];system=payload['messages'][0]['content']
        self.assertIn(CONSTRAINT_TEMPLATE.format(mood_val=0),system)
        self.assertIn('本次最多80字3句',system)
        self.assertEqual(payload['messages'][1:-1],original)
        self.assertEqual(payload['max_tokens'],self.cfg.llm.api_max_tokens)
        self.assertTrue(system.startswith(self.cfg.llm.system_prompt))

    def test_short_local_budget_does_not_truncate_an_escalated_cloud_answer(self):
        self.cfg.llm.local_max_chars=10;self.cfg.llm.local_max_tokens=16
        answer='云端回答可以保留更多信息。这里是第二句话。'
        def transport(request,timeout,*args):
            payload=json.loads(request.data);self.requests.append(payload)
            if len(self.requests)==1:raise TimeoutError('synthetic local timeout')
            return answer
        with patch.object(self.client,'_read_reply',side_effect=transport):
            self.assertEqual(self.client.stream('今天有点累'),answer)
        self.assertEqual(self.requests[0]['max_tokens'],16)
        self.assertEqual(self.requests[1]['max_tokens'],self.cfg.llm.api_max_tokens)

    def test_history_helper_discards_nontext_images_and_incomplete_pairs(self):
        history=[{'role':'system','content':'not history'},
                 {'role':'user','content':[{'type':'image_url','image_url':{'url':'PRIVATE_IMAGE'}}]},
                 {'role':'assistant','content':'image reply'},
                 {'role':'user','content':'recent question'},
                 {'role':'assistant','content':'recent answer'},
                 {'role':'user','content':'incomplete'}]
        result=bounded_local_history(history,3,64)
        self.assertEqual(result,history[3:5]);self.assertNotIn('PRIVATE_IMAGE',str(result))
        self.assertEqual(bounded_local_history(history,1,1),[])

    def test_compact_speech_rules_have_one_limit_and_are_short(self):
        rules=compact_local_rules(-3,20,1)
        self.assertEqual(rules.count('20字'),1);self.assertIn('情绪基准-3',rules)
        self.assertLess(len(rules),55)


if __name__=='__main__':unittest.main()
