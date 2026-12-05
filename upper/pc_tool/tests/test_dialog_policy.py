"""No real API, microphone, speaker or servo is used in these regression tests."""
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from core.config import Config
from app.services.local_dialog import LocalAIClient, ConversationService
from app.services.conversation_policy import (MoodStore, build_final_prompt,
    clean_tts_output, normalize_input, update_mood_value, reject_echo)

class SpeechPolicyTest(unittest.TestCase):
    def test_streamed_first_sentence_is_not_replayed_at_completion(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg=Config();cfg.base_dir=Path(tmp)
            app=SimpleNamespace(config=cfg,tts=MagicMock(),data=MagicMock())
            service=ConversationService(app)
            service._complete('如何处理','请保持距离。随后联系值班人员。',time.monotonic(),
                              'DeepSeek',thinking=True,spoken_prefix='请保持距离。')
            app.tts.enqueue.assert_called_once_with('随后联系值班人员。')

    def test_reasoning_code_annotations_lists_and_metadata_never_reach_tts(self):
        raw='<think>内部推理</think>\n# 回答\n1. **镜头已接好**（备注：别读）\n```python\nprint(1)\n```\n当前情绪值是5。'
        self.assertEqual(clean_tts_output(raw),'镜头已接好')
        self.assertEqual(clean_tts_output('<think>还未结束的推理'),'')
        self.assertEqual(clean_tts_output('正常回答。<analysis>秘密</analysis>'),'正常回答。')

    def test_length_sentence_limits_and_single_paragraph(self):
        self.assertEqual(clean_tts_output('第一句。\n第二句。第三句。第四句。',80,3),'第一句。 第二句。第三句。')
        self.assertLessEqual(len(clean_tts_output('长'*200,50,1)),50)
        self.assertEqual(clean_tts_output('你好。更多内容。',50,1),'你好。')
        self.assertNotIn('\n',clean_tts_output('请看\n下面'))

    def test_input_validation_and_prompt_mood(self):
        self.assertEqual(normalize_input('  你好\x00\n世界 '),'你好 世界')
        with self.assertRaises(ValueError):normalize_input('字'*2001)
        self.assertIn('当前情绪基准值 = -10',build_final_prompt('你好',-20))
        self.assertTrue(reject_echo('你好，今天和我说句话。','你好今天和我说句话'))
        self.assertFalse(reject_echo('二加二等于四。','二加二等于多少'))

    def test_mood_bounds_and_restart_persistence(self):
        self.assertEqual(update_mood_value(10,'谢谢，好棒'),10)
        self.assertEqual(update_mood_value(-10,'不对，错了'),-10)
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)/'mood.json';s=MoodStore(p)
            self.assertEqual(s.complete_turn('谢谢，厉害'),2)
            self.assertEqual(MoodStore(p).value,2)
            p.write_text('corrupted',encoding='utf-8');self.assertEqual(MoodStore(p).value,0)

    def test_only_one_cleaned_utterance_is_enqueued_and_recorded(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg=Config();cfg.base_dir=Path(tmp)
            app=SimpleNamespace(config=cfg,tts=MagicMock(),data=MagicMock())
            service=ConversationService(app)
            service._complete('谢谢','<think>不能读</think>**收到**（说明）。',time.monotonic(),'本地模型')
            app.tts.enqueue.assert_called_once_with('收到。')
            self.assertEqual(app.data.record_dialog.call_args.args,('assistant','收到。'))
            self.assertEqual(MoodStore(Path(tmp)/cfg.llm.mood_path).value,1)

class RoutingTest(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.cfg=Config();self.cfg.base_dir=Path(self.temp.name)
        self.requests=[];requests=self.requests
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*args):pass
            def do_POST(self):
                payload=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                requests.append((self.path,dict(self.headers),payload))
                if self.path.startswith('/failure'):
                    self.send_response(500);self.end_headers();return
                if self.path.startswith('/json'):
                    self.send_response(200);self.send_header('Content-Type','application/json');self.end_headers()
                    self.wfile.write(json.dumps({'choices':[{'message':{'content':'**非流式回答**（注释）。'}}]}).encode())
                    return
                self.send_response(200);self.send_header('Content-Type','text/event-stream');self.end_headers()
                for part in ['<think>内部过程','</think>**这是回答**（注释）。']:
                    self.wfile.write(('data: '+json.dumps({'choices':[{'delta':{'content':part}}]})+'\n\n').encode())
                self.wfile.write(b'data: [DONE]\n\n')
        self.server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
        threading.Thread(target=self.server.serve_forever,daemon=True).start()
        self.addCleanup(self.server.server_close);self.addCleanup(self.server.shutdown)
        self.base='http://127.0.0.1:'+str(self.server.server_port)
        self.cfg.llm.endpoint=self.base+'/local/v1/chat/completions'
        self.cfg.llm.api_endpoint=self.base+'/remote/v1/chat/completions'
        self.cfg.llm.api_model='prepared-api-model';self.cfg.llm.api_enabled=True
        self.env=patch.dict(os.environ,DEEPSEEK_API_KEY='test-only-secret');self.env.start();self.addCleanup(self.env.stop)
        self.client=LocalAIClient(self.cfg)

    def test_instant_reply_uses_local_without_bearer_and_hides_raw_reasoning(self):
        # Bare greetings now use the existing fixed reply; exercise an open turn.
        changes=[];result=self.client.stream('你好，陪我聊聊',on_delta=changes.append)
        path,headers,payload=self.requests[-1]
        self.assertIn('/local/',path);self.assertNotIn('Authorization',headers)
        self.assertTrue(payload['chat_template_kwargs']['enable_thinking'])
        self.assertEqual(payload['reasoning_budget_tokens'],32)
        self.assertEqual(result,'这是回答。');self.assertEqual(changes[0],'')
        self.assertNotIn('内部过程',str(changes)+str(self.client.history))
        self.assertIn('情绪基准0',payload['messages'][0]['content'])

    def test_explicit_deep_analysis_uses_api_with_auth_and_no_local_template_parameters(self):
        self.client.stream('请深入分析为什么会这样')
        path,headers,payload=self.requests[-1]
        self.assertIn('/remote/',path);self.assertEqual(headers['Authorization'],'Bearer test-only-secret')
        self.assertNotIn('chat_template_kwargs',payload);self.assertEqual(self.client.last_source,'思考API')
        self.assertIn('当前情绪基准值 = 0',payload['messages'][0]['content'])

    def test_device_readings_are_not_invented_without_fresh_feedback(self):
        service=ConversationService(SimpleNamespace(config=self.cfg))
        self.assertIn('不能编造',service._device_context('现在PWM是多少'))
        self.assertIn('没有有效',service._servo_answer('现在PWM是多少'))
        self.assertIn('不回传实际角度',service._servo_answer('手动扳动后PWM读数没变'))
        state={'healthy':True,'pan_us':1420,'tilt_us':1550,'battery_mv':11980}
        service.app.control=SimpleNamespace(snapshot=lambda:{'gimbal':state})
        self.assertEqual(service._servo_answer('舵机参数是多少'),'底座1420微秒，俯仰1550微秒，电池11.98伏。')

    def test_simple_detection_status_is_local_and_factual(self):
        app=SimpleNamespace(config=self.cfg,
            camera=SimpleNamespace(stats=lambda:{'state':'online'}),
            vision=SimpleNamespace(status=lambda:{'ready':True,'analyzer':True,'detect_fps':9.5}),
            safety=SimpleNamespace(status=lambda:{'stage':'ready'}))
        answer=ConversationService(app)._detection_answer('当前安全检测运行正常吗')
        self.assertIn('摄像头在线',answer);self.assertIn('9.5赫兹',answer)
        self.assertIn('安全检测运行中',answer)

    def test_non_streaming_compatible_response_is_also_cleaned(self):
        self.cfg.llm.api_endpoint=self.base+'/json/v1/chat/completions'
        self.assertEqual(self.client.stream('思考一下',route='api'),'非流式回答。')

    def test_forced_api_without_configuration_is_actionable_and_never_contacts_remote(self):
        self.cfg.llm.api_enabled=False
        with self.assertRaisesRegex(RuntimeError,'未启用'):
            self.client.stream('复杂问题',route='api')
        self.assertEqual(self.requests,[])

    def test_missing_deepseek_key_reports_exact_file_without_leaking_a_secret(self):
        self.cfg.llm.api_key_env=''
        self.cfg.llm.api_key_file='secrets/deepseek_api_key.txt'
        ready,note=self.client.api_status()
        self.assertFalse(ready)
        self.assertIn(str(Path(self.temp.name)/'secrets/deepseek_api_key.txt'),note)
        with self.assertRaisesRegex(RuntimeError,'密钥缺失'):
            self.client.stream('复杂问题',route='api')
        self.assertEqual(self.requests,[])

    def test_api_failure_falls_back_once_without_leaking_key_into_history(self):
        self.cfg.llm.api_endpoint=self.base+'/failure/v1/chat/completions'
        self.assertEqual(self.client.stream('请深入分析错误'),'这是回答。')
        self.assertEqual(len(self.requests),2);self.assertIn('/local/',self.requests[-1][0])
        self.assertNotIn('test-only-secret',str(self.client.history)+self.client.last_note)

    def test_images_stay_local_until_api_image_upload_enabled(self):
        self.client.stream('分析当前画面',image='YWJj')
        self.assertEqual(len(self.requests),1);self.assertIn('/local/',self.requests[0][0])
        self.assertNotIn('image_url',str(self.client.history))

    def test_cancelled_turn_never_contacts_server_or_changes_mood_or_history(self):
        self.assertEqual(self.client.stream('谢谢',stopped=lambda:True),'')
        self.assertEqual(self.requests,[]);self.assertEqual(self.client.history,[])
        self.assertFalse((self.cfg.root_dir()/self.cfg.llm.mood_path).exists())

if __name__=='__main__':unittest.main()
