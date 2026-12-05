"""Pin all model requests to the cloud, even when legacy local flags remain."""
from pathlib import Path
import json,tempfile,threading,time,unittest
from types import SimpleNamespace
from unittest.mock import MagicMock,patch
from core.config import Config
from app.services.local_dialog import LocalAIClient,ConversationService
from app.services.llm import LlmClient
from app.services.conversation_policy import API_IDENTITY_REPLY

class ApiOnlyTest(unittest.TestCase):
    def setUp(self):
        folder=tempfile.TemporaryDirectory();self.addCleanup(folder.cleanup)
        self.cfg=Config();self.cfg.base_dir=Path(folder.name);self.cfg.llm.api_only=True
        self.cfg.llm.api_enabled=True;self.cfg.llm.api_endpoint='https://api.example.test/v1/chat/completions'
        self.cfg.llm.endpoint='http://127.0.0.1:8080/v1/chat/completions'
        self.client=LocalAIClient(self.cfg);self.client._api_key=lambda:'synthetic-key'
        self.requests=[]

    def transport(self,request,*args):
        self.requests.append(request);return '可以慢慢说。'

    def test_all_requested_modes_use_the_api_without_a_local_attempt(self):
        with patch.object(self.client,'_read_reply',side_effect=self.transport):
            for mode in ('auto','local','api'):
                self.client.stream('今天有点累，陪我聊聊。',route=mode)
        self.assertEqual(len(self.requests),3)
        self.assertTrue(all('api.example.test' in r.full_url for r in self.requests))
        self.assertTrue(all(r.get_header('Authorization')=='Bearer synthetic-key' for r in self.requests))
        self.assertFalse(self.client.last_metrics['upgraded_to_api'])

    def test_cloud_failure_never_uses_local_despite_legacy_fallback_enabled(self):
        self.cfg.llm.api_fallback_local=True
        with patch.object(self.client,'_read_reply',side_effect=TimeoutError('cloud unavailable')) as call:
            with self.assertRaisesRegex(RuntimeError,'思考API'):
                self.client.stream('今天有点累。',route='auto')
        self.assertEqual(call.call_count,1)
        self.assertIn('api.example.test',call.call_args.args[0].full_url)
        self.assertEqual(self.client.history,[])

    def test_missing_api_configuration_never_probes_local(self):
        self.client._api_key=lambda:''
        with patch.object(self.client,'_read_reply') as call:
            with self.assertRaisesRegex(RuntimeError,'密钥缺失'):self.client.stream('聊聊天。')
        call.assert_not_called()

    def test_images_and_explicit_offline_requests_cannot_trigger_local_model(self):
        with patch.object(self.client,'_read_reply') as call:
            with self.assertRaisesRegex(RuntimeError,'画面接入'):
                self.client.stream('请看当前画面。',image='synthetic-image',route='local')
            with self.assertRaisesRegex(RuntimeError,'未发送'):
                self.client.stream('请只在本地回答，别上传。',route='local')
        call.assert_not_called()

    def test_identity_and_route_commands_cannot_reenable_local(self):
        with patch.object(self.client,'_read_reply') as call:
            self.assertEqual(self.client.stream('你使用的什么模型？'),API_IDENTITY_REPLY)
            self.assertEqual(self.client._api_confirmation_until,0.)
            for command in ('切回自动','切换到本地','切换到API'):
                self.assertIn('DeepSeek API',self.client.stream(command))
                self.assertEqual(self.client.session_route,'api')
        call.assert_not_called()
        self.client.reset_context();self.assertEqual(self.client.session_route,'api')

    def test_legacy_local_client_stays_disabled_after_hot_config_apply(self):
        old=LlmClient(enabled=False);old.apply_config(self.cfg.llm)
        self.assertFalse(old.enabled)
        with patch.object(old,'_http_json') as call:self.assertEqual(old.probe(),'')
        call.assert_not_called()

    def test_conversation_queue_never_sends_offline_requests_or_falls_back_to_camera(self):
        self.cfg.tts.enabled=False
        service=ConversationService(SimpleNamespace(config=self.cfg,tts=MagicMock(),data=MagicMock(),log=MagicMock()))
        service.client.prepare_asr=lambda:None;service.client.stream=MagicMock(side_effect=AssertionError('No request allowed'))
        self.assertEqual(service.reply_route,'api')
        service.set_reply_route('local');self.assertEqual(service.reply_route,'api')
        self.assertTrue(service.submit('请只用本地回答，今天有点累。',route='local'))
        worker=threading.Thread(target=service._work,daemon=True);worker.start();end=time.monotonic()+2
        while service._jobs.unfinished_tasks and time.monotonic()<end:time.sleep(.005)
        service._stop.set();worker.join(1)
        self.assertFalse(service._jobs.unfinished_tasks)
        self.assertIn('未发送',service.snapshot()['answer']);service.client.stream.assert_not_called()

if __name__=='__main__':unittest.main()
