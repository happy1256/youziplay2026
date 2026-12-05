import io,struct,types,unittest,wave,threading
from pathlib import Path
from unittest.mock import patch
from app.services.tts_local import QueuedSpeaker
from app.services.local_dialog import ConversationService

def wav(rate=22050,channels=1,width=2):
    out=io.BytesIO()
    with wave.open(out,'wb') as w:
        w.setnchannels(channels);w.setsampwidth(width);w.setframerate(rate)
        w.writeframes((struct.pack('<h',2000) if width==2 else b'\x80')*channels*(rate//10))
    return out.getvalue()

class AudioFormatTest(unittest.TestCase):
    def test_board_format_keeps_duration_and_downmixes_stereo(self):
        audio=QueuedSpeaker._board_pcm(wav(channels=2))
        with wave.open(io.BytesIO(audio),'rb') as w:
            self.assertEqual((w.getframerate(),w.getnchannels(),w.getsampwidth()),(48000,1,2))
            self.assertAlmostEqual(w.getnframes()/48000,.1,delta=1/22050)
            self.assertEqual(struct.unpack('<h',w.readframes(1))[0],2000)

    def test_unsigned_eight_bit_silence_stays_silent(self):
        audio=QueuedSpeaker._board_pcm(wav(rate=16000,width=1))
        with wave.open(io.BytesIO(audio),'rb') as w:self.assertEqual(set(w.readframes(w.getnframes())),{0})

    def test_only_board_output_is_converted_and_uses_named_card(self):
        for device,expected in (('plughw:CARD=ascend310b,DEV=0',48000),('plughw:CARD=USB,DEV=0',22050)):
            speaker=QueuedSpeaker(engine='piper',alsa_device=device);self.addCleanup(speaker.shutdown)
            def execute(command,*args,**kwargs):
                with wave.open(str(command[-1]),'rb') as w:self.assertEqual(w.getframerate(),expected)
                return True
            with patch.object(speaker,'_execute',side_effect=execute),patch('app.services.tts_local.subprocess.run') as route:
                self.assertTrue(speaker._play_audio(wav(),speaker._revision,False))
                if expected==48000:self.assertEqual(route.call_args.args[0][:3],['amixer','-c','ascend310b'])
                else:route.assert_not_called()

class ExplicitWakeTest(unittest.TestCase):
    def service(self):
        service=object.__new__(ConversationService);service._awake_until=0;service.values={}
        service._lock=threading.RLock();service._wake_hold=False
        service.app=types.SimpleNamespace(config=types.SimpleNamespace(llm=types.SimpleNamespace(enabled=True,
            wake_window_seconds=45,wake_phrases='你好小杨'),tts=types.SimpleNamespace(enabled=True)),start_audio=lambda:True)
        service.voice_cache=types.SimpleNamespace(enqueue=lambda key:True)
        service.update=lambda **values:service.values.update(values)
        return service

    def test_explicit_start_opens_dialogue_window(self):
        service=self.service();service.listen(True,activate=True)
        self.assertTrue(service._wake('巡查发现异常怎么办')[0])
        self.assertEqual(service.values['source'],'已唤醒')

    def test_background_listening_retains_wake_gate(self):
        service=self.service();service.listen(True)
        self.assertFalse(service._wake('普通环境声音')[0])
        self.assertTrue(service._wake('你好小杨')[0])

    def test_microphone_failure_does_not_claim_listening_or_wake(self):
        service=self.service();service.app.start_audio=lambda:False
        self.assertFalse(service.listen(True,activate=True))
        self.assertFalse(service.values['listening'])
        self.assertIn('麦克风启动失败',service.values['error'])
        self.assertEqual(service._awake_until,0)

    def test_recording_busy_or_microphone_failed_has_actionable_error(self):
        service=self.service();service.snapshot=lambda:{'stage':'生成回复'}
        self.assertFalse(service.record_once())
        self.assertIn('停止回复',service.values['error'])
        service.snapshot=lambda:{'stage':'待命'};service.app.start_audio=lambda:False
        self.assertFalse(service.record_once())
        self.assertEqual(service.values['stage'],'错误')
        self.assertIn('未开始录音',service.values['error'])
