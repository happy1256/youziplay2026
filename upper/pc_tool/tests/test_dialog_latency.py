"""Bounded streaming and voice pipeline tests; no physical audio or real API calls."""
import io,json,queue,tempfile,threading,time,types,unittest
from collections import deque
from pathlib import Path
from unittest.mock import MagicMock,patch
from core.config import Config
from app.services.asr_stream import StreamingVosk
from app.services.audio import AudioMonitor,CHUNK
from app.services.dialog_audio import DialogAudioCache,SpeechChunks,preset_key
from app.services.local_dialog import LocalAIClient,ConversationService
from app.services.tts_local import QueuedSpeaker

class FakeVoice:
    engine='piper';voice='huayan';speed=165;volume=60;piper_endpoint='http://127.0.0.1:8179'
    piper_length_scale=1.15;rvc_enabled=False;rvc_endpoint='';_revision=0;busy=False
    def __init__(self):self.events=[];self.done=threading.Event()
    def enqueue(self,text):self.events.append(text);self.done.set();return True
    def enqueue_file(self,path):return False
    def stop(self):pass
    def _synthesize(self,text,revision):return b'RIFF'+b'0'*1200

class StreamASRTest(unittest.TestCase):
    def recognizer(self):
        accepted=threading.Event()
        class Recognizer:
            def __init__(self,model,rate):self.lang=model
            def SetWords(self,value):pass
            def AcceptWaveform(self,data):accepted.set();return False
            def PartialResult(self):return json.dumps({'partial':'你好'})
            def FinalResult(self):
                words=[dict(word='你',conf=.9),dict(word='好',conf=.9)] if self.lang=='zh' else [dict(word='no',conf=.2)]
                return json.dumps({'result':words})
        return Recognizer,accepted
    def test_audio_is_decoded_before_endpoint_and_bilingual_confidence_is_preserved(self):
        recognizer,accepted=self.recognizer()
        with patch.dict('sys.modules',vosk=types.SimpleNamespace(KaldiRecognizer=recognizer)):
            session=StreamingVosk({'zh':('', 'zh'),'en':('', 'en')},'auto',lambda data:data)
            self.addCleanup(session.close);self.assertTrue(session.feed(b'voice'))
            self.assertTrue(accepted.wait(1));self.assertFalse(session._ended.is_set())
            self.assertEqual(session.finish(),'你好')
    def test_low_confidence_and_cancelled_sessions_cannot_create_requests(self):
        recognizer,_=self.recognizer()
        with patch.dict('sys.modules',vosk=types.SimpleNamespace(KaldiRecognizer=recognizer)):
            session=StreamingVosk({'en':('', 'en')},'en',lambda data:data)
            self.addCleanup(session.close);session.feed(b'voice');self.assertEqual(session.finish(),'')
            other=StreamingVosk({'en':('', 'en')},'en',lambda data:data)
            self.assertEqual(other.finish(cancelled=lambda:True),'')
    def test_audio_backlog_is_bounded_and_failure_is_explicit(self):
        entered=threading.Event();release=threading.Event()
        class Slow:
            def __init__(self,*a):pass
            def SetWords(self,*a):pass
            def AcceptWaveform(self,data):entered.set();release.wait(2);return False
            def FinalResult(self):return '{}'
        try:
            with patch.dict('sys.modules',vosk=types.SimpleNamespace(KaldiRecognizer=Slow)):
                session=StreamingVosk({'zh':('',None)},'zh',lambda d:d);self.addCleanup(session.close)
                session.feed(b'one');self.assertTrue(entered.wait(1))
                for _ in range(130):session.feed(b'two')
                self.assertLessEqual(session._queues[0].qsize(),128)
                with self.assertRaises(RuntimeError):session.finish()
        finally:release.set()

class CaptureAndVADTest(unittest.TestCase):
    def test_short_pipe_reads_are_coalesced_without_opening_another_microphone(self):
        monitor=AudioMonitor();data=b'\x20\x00'*(CHUNK*2)
        monitor._process=types.SimpleNamespace(stdout=io.BytesIO(data),poll=lambda:0)
        monitor._loop();sequence,frames,gap=monitor.pcm_since(0)
        enhanced=b''.join(pcm for _,pcm in frames)
        self.assertEqual(sequence,2);self.assertEqual(len(enhanced),len(data))
        self.assertTrue(monitor.provides_asr_pcm)
        self.assertTrue(all(len(pcm)==CHUNK*2 for _,pcm in frames));self.assertFalse(gap)
    def test_stale_cursor_is_detected_instead_of_renewing_old_audio(self):
        monitor=AudioMonitor();monitor._pcm_sequence=200
        monitor._pcm_chunks.extend([(199,time.monotonic(),b'a'),(200,time.monotonic(),b'b')])
        seq,frames,gap=monitor.pcm_since(10);self.assertTrue(gap);self.assertEqual(seq,200)
        self.assertEqual(monitor.pcm_since(200)[1],[])
    def test_repeated_level_sample_does_not_falsely_count_as_sustained_speech(self):
        cfg=Config();cfg.llm.stream_asr=False;clock=[0.]
        app=types.SimpleNamespace(config=cfg,tts=FakeVoice(),audio=MagicMock())
        app.audio.running=True;app.audio_level=lambda:dict(dbfs=-20 if clock[0]<.5 else -90,sequence=1 if clock[0]<.5 else 2)
        service=ConversationService(app);service._listen=True
        class ClockStop:
            def wait(self,seconds):clock[0]+=seconds;return clock[0]>1.5
        service._stop=ClockStop()
        with patch('app.services.local_dialog.time.monotonic',side_effect=lambda:clock[0]):service._vad()
        app.audio.save_last.assert_not_called()
    def test_stream_session_is_fed_during_speech_and_submitted_once_at_endpoint(self):
        cfg=Config();cfg.llm.vad_silence_ms=300;clock=[0.];session=MagicMock()
        app=types.SimpleNamespace(config=cfg,tts=FakeVoice(),audio=MagicMock())
        app.audio.running=True;app.audio.pcm_since.return_value=(1,[(1,b'pcm')],False)
        app.audio_level=lambda:dict(dbfs=-20 if clock[0]<.8 else -90,sequence=int(clock[0]*10))
        service=ConversationService(app);service._listen=True;service.client.streaming_asr=MagicMock(return_value=session)
        class ClockStop:
            def wait(self,seconds):clock[0]+=seconds;return clock[0]>1.6
        service._stop=ClockStop()
        with patch('app.services.local_dialog.time.monotonic',side_effect=lambda:clock[0]):service._vad()
        self.assertGreater(session.feed.call_count,2);session.end.assert_called_once()
        self.assertEqual(service._jobs.qsize(),1);self.assertIs(service._jobs.get_nowait()[1],session)
        app.audio.save_last.assert_not_called()

class PresetAndChunkTest(unittest.TestCase):
    def test_only_fixed_small_talk_uses_preset_routes(self):
        self.assertEqual(preset_key('你好！'),'hello_zh');self.assertEqual(preset_key('谢谢你'),'thanks_zh')
        self.assertIsNone(preset_key('你好，怎么检查摄像头？'))
        self.assertIsNone(preset_key('请旋转云台'))
    def test_cached_voice_preserves_voice_settings_and_never_synthesizes_on_a_hit(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg=Config();cfg.base_dir=Path(tmp);voice=FakeVoice();cache=DialogAudioCache(cfg,voice)
            path=cache.ensure('hello_zh');voice.enqueue_file=MagicMock(return_value=True)
            voice._synthesize=MagicMock(side_effect=AssertionError('cached hit must not synthesize'))
            self.assertTrue(cache.enqueue('hello_zh'));voice.enqueue_file.assert_called_once_with(path)
            voice.piper_length_scale=1.4;self.assertNotEqual(cache.path('hello_zh'),path)
    def test_complete_sentences_and_punctuated_clauses_are_never_repeated(self):
        played=[];chunks=SpeechChunks(lambda part:played.append(part) or True)
        for value in ('先检查。','先检查。再报告','先检查。再报告。'):chunks.feed(value)
        chunks.feed('先检查。再报告。',final=True)
        self.assertEqual(played,['先检查。','再报告。'])
        played=[];chunks=SpeechChunks(lambda part:played.append(part) or True)
        text='请先确认周边环境是否安全，再通知值班人员。'
        chunks.feed(text[:15]);chunks.feed(text);self.assertEqual(''.join(played),text)
    def test_full_queue_does_not_advance_the_committed_prefix(self):
        chunks=SpeechChunks(lambda _:False);chunks.feed('第一句话。');self.assertEqual(chunks.spoken,'')
        chunks.enqueue=lambda _:True;chunks.feed('第一句话。');self.assertEqual(chunks.spoken,'第一句话。')

class DeepSeekProtocolTest(unittest.TestCase):
    class Response:
        headers={'Content-Type':'text/event-stream'}
        def __init__(self,items,broken=False):self.items=items;self.broken=broken
        def __enter__(self):return self
        def __exit__(self,*args):pass
        def __iter__(self):
            for fields in self.items:yield ('data: '+json.dumps({'choices':[fields]})+'\n\n').encode()
            if self.broken:raise OSError('synthetic connection drop')
            yield b'data: [DONE]\n\n'
    def client(self):
        cfg=Config();cfg.llm.api_enabled=True;cfg.llm.api_fallback_local=False
        client=LocalAIClient(cfg);client._api_key=lambda:'fake-unit-key';return client
    def test_thinking_has_an_independent_budget_and_reasoning_is_not_spoken_or_saved(self):
        client=self.client();spoken=[];progress=[]
        response=self.Response([{'delta':{'reasoning_content':'private synthetic reasoning'}},
            {'delta':{'content':'请保持距离。'}},{'delta':{'content':'随后联系值班人员。'}}])
        with patch('app.services.local_dialog.urllib.request.urlopen',return_value=response) as call:
            answer=client.stream('为什么',route='api',on_delta=spoken.append,on_reasoning=lambda:progress.append(True))
        body=json.loads(call.call_args.args[0].data)
        self.assertEqual(body['thinking'],{'type':'enabled'});self.assertEqual(body['reasoning_effort'],'low')
        self.assertEqual(body['max_tokens'],2048);self.assertNotIn('temperature',body)
        self.assertTrue(progress);self.assertNotIn('reasoning',str(spoken)+str(client.history))
        self.assertEqual(answer,'请保持距离。随后联系值班人员。')
    def test_thinking_only_budget_exhaustion_is_not_a_blank_success(self):
        client=self.client();response=self.Response([{'delta':{'reasoning_content':'x'},'finish_reason':'length'}])
        with patch('app.services.local_dialog.urllib.request.urlopen',return_value=response):
            with self.assertRaises(RuntimeError):client.stream('为什么',route='api')
        self.assertFalse(client.history)
    def test_partial_answer_failure_never_silently_switches_models(self):
        client=self.client();client.config.llm.api_fallback_local=True
        response=self.Response([{'delta':{'content':'先保持距离。'}}],True)
        with patch('app.services.local_dialog.urllib.request.urlopen',return_value=response) as call:
            with self.assertRaisesRegex(RuntimeError,'尚未完整'):client.stream('为什么',route='api')
        self.assertEqual(call.call_count,1)
    def test_cancel_interrupts_existing_socket_without_waiting_for_http_close(self):
        client=self.client();connection=MagicMock()
        client._reply_response=types.SimpleNamespace(fp=types.SimpleNamespace(raw=types.SimpleNamespace(_sock=connection)))
        client.cancel_request();connection.shutdown.assert_called_once()

class DialogueFlowTest(unittest.TestCase):
    def service(self,tmp):
        cfg=Config();cfg.base_dir=Path(tmp);cfg.llm.api_enabled=True
        cfg.tts.thinking_audio_path='data/voice/alerts/class_-1.wav'
        app=types.SimpleNamespace(config=cfg,tts=FakeVoice(),data=MagicMock(),log=lambda _:None)
        service=ConversationService(app);service.client.prepare_asr=lambda:None
        return service,app
    def run_job(self,service,text):
        service.submit(text);thread=threading.Thread(target=service._work,daemon=True);thread.start()
        deadline=time.monotonic()+2
        while service._jobs.unfinished_tasks and time.monotonic()<deadline:time.sleep(.01)
        service._stop.set();thread.join(1);self.assertFalse(service._jobs.unfinished_tasks)
    def test_small_talk_does_not_call_any_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            service,app=self.service(tmp);service.client.stream=MagicMock(side_effect=AssertionError('no model for preset'))
            self.run_job(service,'你好');self.assertEqual(app.tts.events,['你好，我在。'])
    def test_local_ack_starts_before_api_and_every_final_sentence_is_said_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            service,app=self.service(tmp);order=[]
            enqueue=app.tts.enqueue
            app.tts.enqueue=lambda text:order.append(text) or enqueue(text)
            service.client.api_status=lambda:(True,'configured')
            def stream(text,image,delta,cancelled,**kwargs):
                order.append('API_START');self.assertEqual(kwargs['route'],'api')
                service.client.last_source='思考API';kwargs['on_reasoning']()
                delta('先确认安全。');delta('先确认安全。再报告。');return '先确认安全。再报告。'
            service.client.stream=stream;self.run_job(service,'请深入分析今天怎么巡查')
            self.assertEqual(order,['收到，我想一下。','API_START','先确认安全。','再报告。'])

class PrefetchTTSTest(unittest.TestCase):
    def test_next_sentence_is_synthesized_while_current_audio_is_playing(self):
        voice=QueuedSpeaker(enabled=True,engine='piper');self.addCleanup(voice.shutdown)
        playing=threading.Event();prepared=threading.Event();release=threading.Event();finished=threading.Event();heard=[]
        def synth(text,revision):
            if text=='second':prepared.set()
            return text.encode()
        def play(audio,revision,alert):
            if audio==b'first':playing.set();release.wait(2)
            heard.append(audio)
            if audio==b'second':finished.set()
            return True
        voice._synthesize=synth;voice._play_audio=play
        try:
            voice.enqueue('first');self.assertTrue(playing.wait(1))
            voice.enqueue('second');self.assertTrue(prepared.wait(.5))
        finally:release.set()
        self.assertTrue(finished.wait(1));self.assertEqual(heard,[b'first',b'second'])
    def test_stop_cancels_both_synthesis_and_playback_processes(self):
        voice=QueuedSpeaker(enabled=True,engine='piper');self.addCleanup(voice.shutdown)
        a,b=object(),object();voice._processes={a,b};voice._process=b
        with patch.object(voice,'_terminate') as stop:
            voice.stop();self.assertEqual({call.args[0] for call in stop.call_args_list},{a,b})
        voice._processes.clear();voice._process=None

if __name__=='__main__':unittest.main()
