import io,subprocess,tempfile,time,threading,unittest,wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock,patch
from core.config import Config
from app.services.recognition_hints import HintPolicy,quality_issue,RecognitionHints
from app.services.tts_preferences import apply_hint_preference,apply_tts_preferences
from app.services.tts_local import QueuedSpeaker
from app.services.recognition_hint_cache import RecognitionHintCache

def audio_wave():
    output=io.BytesIO()
    with wave.open(output,'wb') as stream:
        stream.setnchannels(1);stream.setsampwidth(2);stream.setframerate(16000);stream.writeframes(b'\0\0'*1600)
    return output.getvalue()

class HintTests(unittest.TestCase):
    def test_sustained_condition_global_cooldown_and_busy_reset(self):
        policy=HintPolicy(120,2.5)
        self.assertIsNone(policy.choose('far',0));self.assertIsNone(policy.choose('far',2))
        self.assertEqual(policy.choose('far',2.6),'far');policy.attempted(2.6,True)
        self.assertIsNone(policy.choose('pose',3));self.assertIsNone(policy.choose('pose',10))
        self.assertIsNone(policy.choose('pose',122.5));self.assertEqual(policy.choose('pose',122.6),'pose')
        self.assertIsNone(policy.choose('pose',124,False));self.assertIsNone(policy.choose('pose',125))
        self.assertEqual(policy.choose('pose',128),'pose')
    def test_no_face_or_good_face_never_guesses_distance(self):
        self.assertIsNone(quality_issue([]))
        face=lambda ok,reasons:SimpleNamespace(quality={'ok':ok,'reasons':reasons})
        self.assertEqual(quality_issue([face(False,['face_too_small'])]),'far')
        self.assertEqual(quality_issue([face(False,['pose_too_large'])]),'pose')
        self.assertIsNone(quality_issue([face(True,[]),face(False,['face_too_small'])]))
        self.assertIsNone(quality_issue([face(False,['blurred'])]))
    def test_toggle_persists_both_directions_without_interrupting_dialogue(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg=Config();cfg.path=Path(tmp)/'config.json';cfg.base_dir=Path(tmp);cfg.save()
            app=SimpleNamespace(config=cfg,tts=Mock(),alerts=Mock(),recognition_hints=Mock())
            self.assertTrue(apply_hint_preference(app,True));self.assertTrue(Config.load(cfg.path).tts.recognition_hints_enabled)
            apply_tts_preferences(app,.5);self.assertTrue(app.config.tts.recognition_hints_enabled)
            app.tts.reset_mock();self.assertFalse(apply_hint_preference(app,False))
            self.assertFalse(Config.load(cfg.path).tts.recognition_hints_enabled);app.tts.stop.assert_not_called()
            app.tts.apply_config.assert_not_called();self.assertEqual(app.recognition_hints.changed.call_count,2)
    def test_advisory_never_interrupts_a_busy_speaker_or_plays_revoked_hint(self):
        with patch.object(QueuedSpeaker,'_run'):
            speaker=QueuedSpeaker(engine='espeak-ng',rvc_enabled=False);self.addCleanup(speaker.shutdown)
            speaker.available=lambda:True
            speaker._active=True
            with patch.object(speaker,'_synthesize',return_value=b'audio') as synth:
                self.assertFalse(speaker.enqueue_advisory('靠近',lambda:True));synth.assert_not_called()
            speaker._active=False
            self.assertFalse(speaker.enqueue_advisory('靠近',lambda:False))
            folder=tempfile.TemporaryDirectory();self.addCleanup(folder.cleanup)
            path=Path(folder.name)/'hint.wav';path.write_bytes(audio_wave())
            with patch.object(speaker,'_synthesize') as synth:
                self.assertTrue(speaker.enqueue_advisory('靠近',lambda:True,path));synth.assert_not_called()
            self.assertEqual(speaker._queue.qsize(),1)
            speaker._advisory_active=True;speaker.cancel_advisory();self.assertTrue(speaker._preempt.is_set())

    def test_queued_hint_is_discarded_when_a_real_reply_arrives(self):
        original_run=QueuedSpeaker._run
        with patch.object(QueuedSpeaker,'_run'):
            speaker=QueuedSpeaker(engine='espeak-ng',rvc_enabled=False)
        self.addCleanup(speaker.shutdown);speaker.available=lambda:True
        played=[]
        folder=tempfile.TemporaryDirectory();self.addCleanup(folder.cleanup)
        path=Path(folder.name)/'hint.wav';path.write_bytes(audio_wave())
        with patch.object(speaker,'_synthesize',side_effect=lambda text,rev:text.encode()),patch.object(speaker,'_play_audio',side_effect=lambda audio,*args:played.append(audio) or True):
            self.assertTrue(speaker.enqueue_advisory('靠近',lambda:True,path))
            self.assertTrue(speaker.enqueue('正式回复'))
            worker=threading.Thread(target=lambda:original_run(speaker),daemon=True);worker.start()
            deadline=time.monotonic()+1
            while time.monotonic()<deadline and not played:time.sleep(.01)
            speaker._done.set();worker.join(1)
        self.assertEqual(played,['正式回复'.encode()])

    def test_idle_cache_synthesis_cannot_block_the_formal_synthesis_executor(self):
        with tempfile.TemporaryDirectory() as folder:
            with patch.object(QueuedSpeaker,'_run'):speaker=QueuedSpeaker(engine='piper',rvc_enabled=False)
            self.addCleanup(speaker.shutdown)
            cache=RecognitionHintCache(Path(folder));began=threading.Event();release=threading.Event()
            def warming(*args):began.set();release.wait(2);return audio_wave()
            try:
                with patch.object(cache,'_synthesize',side_effect=warming),patch.object(speaker,'_synthesize',return_value=b'formal'):
                    self.assertIsNone(cache.ready_or_warm(speaker,'靠近',lambda:True));self.assertTrue(began.wait(1))
                    self.assertTrue(speaker.enqueue('正式回复'))
                    job=speaker._queue.get_nowait();self.assertEqual(job[3].result(timeout=.3),b'formal')
                    speaker._queue.task_done()
                    release.set();cache.close()
            finally:release.set();cache.close()

    def test_cache_fingerprint_tracks_voice_speed_and_does_not_commit_revoked_audio(self):
        with tempfile.TemporaryDirectory() as folder:
            with patch.object(QueuedSpeaker,'_run'):speaker=QueuedSpeaker(engine='piper',rvc_enabled=False)
            self.addCleanup(speaker.shutdown)
            cache=RecognitionHintCache(Path(folder));permitted=[True]
            try:
                with patch.object(cache,'_synthesize',return_value=audio_wave()):
                    deadline=time.monotonic()+2;first=None
                    while time.monotonic()<deadline and first is None:
                        first=cache.ready_or_warm(speaker,'靠近',lambda:permitted[0]);time.sleep(.01)
                    self.assertIsNotNone(first)
                    speaker.piper_voice='zh_CN-other-medium';speaker.piper_length_scale=2.
                    deadline=time.monotonic()+2;second=None
                    while time.monotonic()<deadline and second is None:
                        second=cache.ready_or_warm(speaker,'靠近',lambda:permitted[0]);time.sleep(.01)
                    self.assertIsNotNone(second);self.assertNotEqual(first,second)
                    speaker.piper_speaker_id=2;permitted[0]=False
                    self.assertIsNone(cache.ready_or_warm(speaker,'靠近',lambda:permitted[0]))
                    self.assertEqual(len(list(Path(folder).glob('*.wav'))),2)
            finally:cache.close()

    def test_cancel_between_final_playback_check_and_process_start_never_starts_audio(self):
        original_run=QueuedSpeaker._run
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'hint.wav';path.write_bytes(audio_wave())
            with patch.object(QueuedSpeaker,'_run'):speaker=QueuedSpeaker(engine='piper',rvc_enabled=False)
            self.addCleanup(speaker.shutdown);finished=threading.Event()
            self.assertTrue(speaker.enqueue_advisory('靠近',lambda:True,path))
            def play(*args):
                speaker.cancel_advisory()
                try:return speaker._execute(['aplay','not-started'],1,speaker._revision,preemptible=True)
                finally:finished.set()
            with patch.object(speaker,'_play_audio',side_effect=play),patch('app.services.tts_local.subprocess.Popen') as process:
                worker=threading.Thread(target=lambda:original_run(speaker),daemon=True);worker.start()
                self.assertTrue(finished.wait(1));speaker._done.set();worker.join(1)
                process.assert_not_called()

    def test_running_playback_continuously_rechecks_advisory_guard(self):
        with patch.object(QueuedSpeaker,'_run'):speaker=QueuedSpeaker(engine='piper',rvc_enabled=False)
        self.addCleanup(speaker.shutdown);valid=[True]
        speaker._active_advisory=SimpleNamespace(advisory_guard=lambda:valid[0],generation=speaker._advisory_generation)
        process=Mock()
        def communicate(**kwargs):
            valid[0]=False;raise subprocess.TimeoutExpired('aplay',.05)
        process.communicate.side_effect=communicate
        with patch('app.services.tts_local.subprocess.Popen',return_value=process),patch.object(speaker,'_terminate') as terminate:
            self.assertFalse(speaker._execute(['aplay'],1,speaker._revision,preemptible=True))
            terminate.assert_called_once_with(process)
        self.assertTrue(speaker._interrupted)

if __name__=='__main__':unittest.main()
