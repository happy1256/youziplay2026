import json
from pathlib import Path
import struct
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import MagicMock,patch
from core.config import Config
from app.services.local_dialog import LocalAIClient,ConversationService
from app.services.tts_local import QueuedSpeaker


class TestEndpoints(unittest.TestCase):
    def setUp(self):
        self.requests=[]
        requests=self.requests
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*args): pass
            def do_POST(self):
                body=self.rfile.read(int(self.headers['Content-Length']))
                requests.append((self.path,body,self.headers['Content-Type']))
                self.send_response(200)
                if self.path=='/inference':
                    self.end_headers();self.wfile.write(json.dumps({'text':'你好 Hello'}).encode())
                else:
                    self.send_header('Content-Type','text/event-stream');self.end_headers()
                    for text in ['你好','，Hello。']:
                        self.wfile.write(('data: '+json.dumps({'choices':[{'delta':{'content':text}}]})+'\n\n').encode())
                    self.wfile.write(b'data: [DONE]\n\n')
        self.server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
        threading.Thread(target=self.server.serve_forever,daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        cfg=Config()
        cfg.llm.asr_backend='whisper'
        endpoint='http://127.0.0.1:'+str(self.server.server_port)
        cfg.llm.endpoint=endpoint+'/v1/chat/completions'
        cfg.llm.asr_endpoint=endpoint+'/inference'
        self.client=LocalAIClient(cfg)

    def test_multilingual_transcription_upload_is_local_multipart(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'voice.wav';path.write_bytes(b'RIFF-test')
            self.assertEqual(self.client.transcribe(path),'你好 Hello')
        _,body,content_type=self.requests[-1]
        self.assertIn('multipart/form-data',content_type)
        self.assertIn(b'language"\r\n\r\nauto',body)
        self.assertIn(b'RIFF-test',body)

    def test_stream_displays_tokens_and_preserves_only_text_history(self):
        tokens=[]
        result=self.client.stream('What do you see?',image='YWJj',on_delta=tokens.append)
        self.assertEqual(result,'你好，Hello。')
        self.assertEqual(tokens,['你好','你好，Hello。'])
        payload=json.loads(self.requests[-1][1])
        self.assertTrue(payload['chat_template_kwargs']['enable_thinking'])
        self.assertEqual(payload['reasoning_budget_tokens'],32)
        self.assertIn('data:image/jpeg;base64,',payload['messages'][-1]['content'][1]['image_url']['url'])
        self.assertNotIn('image_url',json.dumps(self.client.history))

    def test_cancelled_stream_does_not_add_history(self):
        self.assertEqual(self.client.stream('cancel',stopped=lambda:True),'')
        self.assertEqual(self.client.history,[])


class DialogLifecycleTest(unittest.TestCase):
    def test_quiet_pcm_is_boundedly_normalized_but_silence_is_not(self):
        quiet=struct.pack('<1000h',*([200]*1000))
        boosted=LocalAIClient._normalize_pcm16(quiet)
        self.assertGreater(abs(struct.unpack('<h',boosted[:2])[0]),200)
        self.assertLessEqual(abs(struct.unpack('<h',boosted[:2])[0]),1200)
        silence=b'\0\0'*1000
        self.assertEqual(LocalAIClient._normalize_pcm16(silence),silence)

    def test_prepare_asr_loads_only_selected_language(self):
        import sys,types
        cfg=Config();cfg.llm.asr_backend='vosk';cfg.llm.asr_language='zh'
        loaded=[]
        fake=types.SimpleNamespace(SetLogLevel=lambda value:None,Model=lambda path:loaded.append(path) or object())
        with patch.dict(sys.modules,{'vosk':fake}):LocalAIClient(cfg).prepare_asr()
        self.assertEqual(len(loaded),1);self.assertIn('vosk-cn',loaded[0])

    def test_voice_requires_wake_phrase_and_supports_followup_window(self):
        cfg=Config();app=SimpleNamespace(config=cfg)
        service=ConversationService(app)
        self.assertEqual(service._wake('最近三天有多少陌生人'),(False,''))
        self.assertEqual(service._wake('你好，小杨。最近七天有多少陌生人'),
                         (True,'最近七天有多少陌生人'))
        self.assertEqual(service._wake('再看看可疑人员'),(True,'再看看可疑人员'))

    def test_wake_only_opens_dialog_window(self):
        service=ConversationService(SimpleNamespace(config=Config()))
        self.assertEqual(service._wake('在吗，杨？'),(True,''))
        service=ConversationService(SimpleNamespace(config=Config()))
        self.assertEqual(service._wake('小杨在没？'),(True,''))
        service=ConversationService(SimpleNamespace(config=Config()))
        self.assertEqual(service._wake('你好小阳，请介绍一下'),(True,'请介绍一下'))

    def test_thinking_prompt_prefers_cached_naxida_audio(self):
        cfg=Config();tts=MagicMock();tts.enqueue_file.return_value=True
        service=ConversationService(SimpleNamespace(config=cfg,tts=tts))
        service._thinking_prompt()
        self.assertIn('thinking-naxida.wav',str(tts.enqueue_file.call_args.args[0]))
        tts.enqueue.assert_not_called()

    def test_admin_security_question_uses_database_counts_not_model(self):
        cfg=Config();cfg.tts.enabled=True
        stats=dict(days=3,stranger_people=2,stranger_events=5,unmerged_events=1,
                   suspicious_people=1,suspicious_events=2,truncated=False)
        app=SimpleNamespace(config=cfg,data=SimpleNamespace(security_stats=lambda days:stats))
        service=ConversationService(app)
        answer=service._security_answer('管理员查询：最近3天有多少陌生人和可疑人员进入？')
        self.assertIn('近3天',answer)
        self.assertIn('陌生人2人',answer)
        self.assertIn('可疑人员1人',answer)
        self.assertIn('不会自动算作可疑人员',answer)

    def test_admin_security_question_defaults_to_three_days(self):
        cfg=Config();captured=[]
        empty=dict(days=3,stranger_people=0,stranger_events=0,unmerged_events=0,
                   suspicious_people=0,suspicious_events=0,truncated=False)
        app=SimpleNamespace(config=cfg,data=SimpleNamespace(
            security_stats=lambda days:(captured.append(days) or empty)))
        answer=ConversationService(app)._security_answer('最近有多少陌生人？')
        self.assertEqual(captured,[3])
        self.assertIn('近3天',answer)

    def test_admin_query_parses_seven_days_and_caps_to_retention(self):
        cfg=Config();seen=[]
        def stats(days):
            seen.append(days)
            return dict(days=min(days,30),requested_days=days,retention_days=30,
                stranger_people=0,stranger_events=0,unmerged_events=0,
                suspicious_people=0,suspicious_events=0,truncated=False)
        service=ConversationService(SimpleNamespace(config=cfg,data=SimpleNamespace(security_stats=stats)))
        self.assertIn('近7天',service._security_answer('最近七天有多少陌生人'))
        answer=service._security_answer('最近45天有多少陌生人')
        self.assertIn('只保留近30天记录',answer)
        self.assertEqual(seen,[7,45])

    def test_piper_request_writes_valid_wav_payload(self):
        class Response:
            def __enter__(self):return self
            def __exit__(self,*args):pass
            def read(self):return b'RIFF'+b'0'*1200
        speaker=QueuedSpeaker(enabled=False,engine='piper',piper_endpoint='http://127.0.0.1:8179')
        self.addCleanup(speaker.shutdown)
        with tempfile.TemporaryDirectory() as directory,patch('app.services.tts_local.urllib.request.urlopen',return_value=Response()) as call:
            path=Path(directory)/'piper.wav'
            self.assertTrue(speaker._piper(path,'你好',speaker._revision))
            self.assertTrue(path.read_bytes().startswith(b'RIFF'))
            payload=json.loads(call.call_args.args[0].data)
            self.assertEqual(payload['language'],'zh')
            self.assertGreater(payload['length_scale'],1)

    def test_rvc_request_writes_naxida_wav(self):
        class Response:
            def __enter__(self):return self
            def __exit__(self,*args):pass
            def read(self):return b'RIFF'+b'1'*1200
        speaker=QueuedSpeaker(enabled=False,engine='piper',rvc_enabled=True)
        self.addCleanup(speaker.shutdown)
        with tempfile.TemporaryDirectory() as directory,patch('app.services.tts_local.urllib.request.urlopen',return_value=Response()):
            source=Path(directory)/'source.wav';source.write_bytes(b'RIFF'+b'0'*1200)
            target=Path(directory)/'target.wav'
            self.assertTrue(speaker._rvc(source,target,speaker._revision))
            self.assertTrue(target.read_bytes().startswith(b'RIFF'))

    def test_bilingual_vosk_chooses_confident_transcript(self):
        import sys,types,wave
        cfg=Config();cfg.llm.asr_backend='vosk';cfg.llm.asr_language='auto'
        client=LocalAIClient(cfg)
        client._vosk_models={'zh':('',object()),'en':('',object())}
        class Recognizer:
            def __init__(self,model,rate):self.chinese=model is client._vosk_models['zh'][1]
            def SetWords(self,value):pass
            def AcceptWaveform(self,data):return False
            def FinalResult(self):
                words=[dict(word='你',conf=.9),dict(word='好',conf=.9)] if self.chinese else [dict(word='no',conf=.2)]
                return json.dumps({'result':words})
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'test.wav'
            with wave.open(str(path),'wb') as w:
                w.setnchannels(1);w.setsampwidth(2);w.setframerate(16000);w.writeframes(b'\0\0'*16000)
            with patch.dict(sys.modules,{'vosk':types.SimpleNamespace(KaldiRecognizer=Recognizer)}),patch.object(client,'prepare_asr'):
                self.assertEqual(client.transcribe(path),'你好')

    def test_disabled_dialog_rejects_requests(self):
        cfg=Config();cfg.llm.enabled=False
        dialog=ConversationService(SimpleNamespace(config=cfg))
        self.assertFalse(dialog.submit('hello'))
        self.assertTrue(dialog._jobs.empty())
    def test_queue_is_bounded_and_drops_pending_recording_safely(self):
        app=SimpleNamespace(config=Config())
        service=ConversationService(app)
        self.assertTrue(service.submit('first'))
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'voice.wav';path.write_bytes(b'test')
            self.assertFalse(service.submit(audio=path))
            self.assertFalse(path.exists())

    def test_tts_timeout_is_reported_instead_of_counted_as_spoken(self):
        import subprocess
        speaker=QueuedSpeaker(enabled=False)
        self.addCleanup(speaker.shutdown)
        fake=MagicMock()
        fake.communicate.side_effect=subprocess.TimeoutExpired('aplay',1)
        fake.poll.return_value=None
        with patch('app.services.tts_local.subprocess.Popen',return_value=fake):
            with self.assertRaisesRegex(RuntimeError,'超时'):
                speaker._execute(['aplay'],1,speaker._revision)
        self.assertEqual(speaker.spoken,0)

    def test_camera_unavailable_does_not_make_up_image(self):
        app=SimpleNamespace(config=Config(),camera=SimpleNamespace(latest_with_age=lambda:(None,999)))
        service=ConversationService(app)
        with self.assertRaisesRegex(RuntimeError,'画面'): service._image()


if __name__=='__main__': unittest.main()
