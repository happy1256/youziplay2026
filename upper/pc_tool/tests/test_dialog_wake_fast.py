"""Wake gating, continuous turns and fast API answers without audio hardware."""
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock,patch
import json,tempfile,threading,time,unittest

from core.config import Config,ConfigError
from app.services.local_dialog import LocalAIClient,ConversationService
from app.services.dialog_routing import api_thinking_enabled
from app.services.conversation_policy import API_IDENTITY_REPLY


class Voice:
    busy=False
    def __init__(self):self.events=[]
    def enqueue(self,text):self.events.append(text);return True
    def enqueue_file(self,path):return False
    def stop(self):pass


class AudioText:
    def __init__(self,text):self.text=text;self.closed=False
    def finish(self,cancelled):return self.text
    def close(self):self.closed=True


class WakeFastTests(unittest.TestCase):
    def service(self):
        folder=tempfile.TemporaryDirectory();self.addCleanup(folder.cleanup)
        cfg=Config();cfg.base_dir=Path(folder.name)
        cfg.llm.api_only=True;cfg.llm.api_enabled=True;cfg.llm.api_auto_thinking=True
        cfg.llm.wake_phrases='你好小杨';cfg.llm.require_wake_word=True;cfg.llm.wake_window_seconds=60.
        data=SimpleNamespace(record_dialog=MagicMock(),backend_summary=lambda **_: {})
        app=SimpleNamespace(config=cfg,tts=Voice(),data=data,start_audio=lambda:True,log=MagicMock())
        service=ConversationService(app);service.client.prepare_asr=lambda:None
        return service

    def run_job(self,service,text='',audio=None):
        self.assertTrue(service.submit(text=text,audio=audio,route='api'))
        worker=threading.Thread(target=service._work,daemon=True);worker.start()
        deadline=time.monotonic()+2
        while service._jobs.unfinished_tasks and time.monotonic()<deadline:time.sleep(.005)
        service._stop.set();worker.join(1)
        self.assertEqual(service._jobs.unfinished_tasks,0)
        return service.snapshot()

    def test_only_configured_full_wake_prefix_can_open_a_sleeping_session(self):
        for text in ('今天有多少人','小杨','小阳在吗','在吗杨','我听见他说你好小杨','你好小张'):
            service=self.service()
            self.assertEqual(service._wake(text),(False,''),text)
            self.assertFalse(service.snapshot()['awake'])
        for text in ('你好，小杨！','你 好 小 杨','你好小羊','你好小阳','你好小洋'):
            service=self.service();self.assertEqual(service._wake(text),(True,''),text)
        self.assertEqual(self.service()._wake('你好，小杨，今天有多少人？'),(True,'今天有多少人？'))

    def test_expiration_counts_from_end_of_processing_and_playback(self):
        service=self.service()
        with patch('app.services.local_dialog.time.monotonic',return_value=10.):
            service._wake('你好小杨')
        service._refresh_wake_window('待命',False,10.)
        with patch('app.services.local_dialog.time.monotonic',return_value=69.):
            self.assertEqual(service._wake('接着聊聊'),(True,'接着聊聊'))
        service._refresh_wake_window('快速回答（DeepSeek）',False,200.)
        service._refresh_wake_window('待命',True,300.)
        service._refresh_wake_window('待命',False,305.)
        with patch('app.services.local_dialog.time.monotonic',return_value=364.):
            self.assertTrue(service.snapshot()['awake'])
            self.assertFalse(service.snapshot()['wake_holding'])
        with patch('app.services.local_dialog.time.monotonic',return_value=366.):
            self.assertEqual(service._wake('普通聊天'),(False,''))
            self.assertFalse(service.snapshot()['awake'])

    def test_automatic_listening_waits_for_wake_and_pause_revokes_window(self):
        service=self.service();self.assertTrue(service.listen(True))
        self.assertFalse(service.snapshot()['awake'])
        service.listen(True,activate=True);self.assertTrue(service.snapshot()['awake'])
        self.assertEqual(service.app.tts.events,['我在呢，请说。'])
        service.listen(False);service.listen(True);self.assertFalse(service.snapshot()['awake'])

    def test_empty_noise_captures_do_not_renew_the_window_but_an_in_progress_question_is_eligible(self):
        service=self.service()
        service._open_wake_window(now=10.);service._refresh_wake_window('待命',False,10.)
        service._refresh_wake_window('收听中',False,65.)
        service._refresh_wake_window('语音识别',False,69.)
        with patch('app.services.local_dialog.time.monotonic',return_value=71.):
            self.assertFalse(service.snapshot()['awake'])
            self.assertEqual(service._wake('普通聊天'),(False,''))
            self.assertEqual(service._wake('刚刚开始问的问题',started_awake=True),(True,'刚刚开始问的问题'))

    def test_new_context_revokes_the_old_wake_and_session_memory(self):
        service=self.service();service._wake('你好小杨');service.client.remember_turn('我叫小李','你好')
        service.client.last_metrics={'backend':'api'};service.update(mood_val=3,first_text_seconds=2.,latency=4.)
        service.reset_context()
        self.assertFalse(service.snapshot()['awake']);self.assertEqual(service.client.history,[])
        self.assertEqual(service.client.last_metrics,{})
        self.assertEqual(service.snapshot()['mood_val'],0);self.assertEqual(service.snapshot()['first_text_seconds'],0.)

    def test_sleeping_background_speech_never_queries_api_or_records_a_turn(self):
        service=self.service();service.client.stream=MagicMock(side_effect=AssertionError('sleeping'))
        clip=AudioText('今天有什么新鲜事')
        state=self.run_job(service,audio=clip)
        self.assertEqual(state['source'],'等待唤醒');self.assertTrue(clip.closed)
        service.client.stream.assert_not_called();service.app.data.record_dialog.assert_not_called()

    def test_cancelled_audio_cannot_reopen_a_reset_wake_window(self):
        service=self.service()
        class CancelledAudio(AudioText):
            def finish(self,cancelled):service.reset_context();return '你好小杨'
        state=self.run_job(service,audio=CancelledAudio(''))
        self.assertFalse(state['awake']);service.app.data.record_dialog.assert_not_called()

    def test_wake_only_is_a_cached_local_reply_and_wake_plus_question_is_preserved(self):
        service=self.service();service.client.stream=MagicMock(side_effect=AssertionError('wake only'))
        self.assertEqual(self.run_job(service,audio=AudioText('你好小杨'))['answer'],'我在呢，请说。')
        service.client.stream.assert_not_called()
        service=self.service();service.client.stream=MagicMock(side_effect=AssertionError('fixed question'))
        self.assertEqual(self.run_job(service,audio=AudioText('你好小杨你是谁'))['answer'],API_IDENTITY_REPLY)

    def test_presets_keep_user_written_content_in_api_only_mode(self):
        for text,key in (('你好','hello_zh'),('谢谢你','thanks_zh'),('再见','bye_zh')):
            service=self.service();service._wake('你好小杨')
            (service.app.config.root_dir()/'dialog_presets.json').write_text(json.dumps({key:'这是之前写好的回答。'}),encoding='utf-8')
            service.client.stream=MagicMock(side_effect=AssertionError('fixed reply'))
            state=self.run_job(service,text)
            self.assertEqual(state['answer'],'这是之前写好的回答。')
            self.assertEqual(service.app.tts.events,['这是之前写好的回答。'])
            self.assertEqual(service.client.last_metrics['backend'],'fixed')
            if key=='bye_zh':self.assertFalse(state['awake'])

    def test_direct_client_presets_and_identity_do_not_need_an_api_key(self):
        client=self.service().client;client._api_key=lambda:''
        with patch.object(client,'_read_reply') as request:
            self.assertEqual(client.stream('谢谢'),'不客气，有需要随时叫我。')
            self.assertEqual(client.stream('你使用的什么模型？'),API_IDENTITY_REPLY)
        request.assert_not_called()

    def test_database_answers_cannot_retain_metrics_from_an_earlier_api_request(self):
        service=self.service();service.client.last_metrics={'backend':'api','api_thinking':True}
        service._voice_demo_answer=lambda text:'已查询数据库，当前没有今日通行记录。'
        service.client.stream=MagicMock(side_effect=AssertionError('database query'))
        state=self.run_job(service,'今天有多少人刷脸进门了？')
        self.assertEqual(state['source'],'本地实时数据')
        self.assertEqual(service.client.last_metrics['backend'],'data')
        self.assertNotIn('api_thinking',service.client.last_metrics)
        service.client.stream.assert_not_called()

    def test_api_fast_and_complex_requests_have_different_payloads(self):
        client=self.service().client;client._api_key=lambda:'fake-unit-key'
        with patch.object(client,'_read_reply',return_value='这是一句完整回答。') as request:
            client.stream('给我一句鼓励的话')
            body=json.loads(request.call_args.args[0].data)
            self.assertEqual(body['thinking'],{'type':'disabled'})
            self.assertNotIn('reasoning_effort',body);self.assertEqual(body['max_tokens'],256)
            self.assertEqual(client.last_source,'DeepSeek API')
            self.assertLess(len(body['messages'][0]['content']),350)
            client.stream('请分步骤分析人脸检测和身份识别的区别')
            body=json.loads(request.call_args.args[0].data)
            self.assertEqual(body['thinking'],{'type':'enabled'});self.assertEqual(body['reasoning_effort'],'low')
            self.assertEqual(body['max_tokens'],2048);self.assertEqual(client.last_source,'思考API')

    def test_user_can_explicitly_request_a_fast_or_deliberate_reply(self):
        cfg=self.service().app.config.llm
        for text in ('为什么会下雨','怎么保持注意力','请用API回答这个问题'):
            self.assertFalse(api_thinking_enabled(cfg,text))
        self.assertTrue(api_thinking_enabled(cfg,'请深入分析这个问题'))
        self.assertFalse(api_thinking_enabled(cfg,'不用思考，直接回答如何优化'))
        cfg.api_thinking=False;self.assertFalse(api_thinking_enabled(cfg,'请深入分析'))
        cfg.api_thinking=True;cfg.api_auto_thinking=False;self.assertTrue(api_thinking_enabled(cfg,'普通聊天'))

    def test_fast_reply_has_no_filler_and_finished_deliberate_reply_cancels_timer(self):
        for question in ('给我一句鼓励的话','请深入分析今天怎么巡查'):
            service=self.service();service.client.api_status=lambda:(True,'ready')
            def stream(text,image,delta,cancelled,**kwargs):
                service.client.last_source='DeepSeek API';delta('请保持耐心。');return '请保持耐心。'
            service.client.stream=stream
            with patch('app.services.local_dialog.threading.Timer') as timer:
                state=self.run_job(service,question)
                if '深入' in question:
                    timer.assert_called_once();timer.return_value.cancel.assert_called_once()
                    timer.call_args.args[1]()  # Even an already-delivered callback is inert.
                else:timer.assert_not_called()
            self.assertEqual(service.app.tts.events,['请保持耐心。'])
            self.assertEqual(state['answer'],'请保持耐心。')

    def test_auto_thinking_configuration_is_validated_and_saved(self):
        service=self.service();cfg=service.app.config
        cfg.llm.validate();path=cfg.root_dir()/'config.json';cfg.save(path)
        self.assertTrue(Config.load(path,base_dir=cfg.root_dir()).llm.api_auto_thinking)
        cfg.llm.api_auto_thinking='true'
        with self.assertRaises(ConfigError):cfg.llm.validate()


if __name__=='__main__':unittest.main()
