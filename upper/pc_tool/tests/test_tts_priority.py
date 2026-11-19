import tempfile,threading,time,unittest
from pathlib import Path
from app.services.tts_local import QueuedSpeaker

class PriorityTTSTest(unittest.TestCase):
    def test_alarm_preempts_dialogue_and_both_dialogue_items_are_preserved(self):
        speaker=QueuedSpeaker(enabled=True,engine='piper');self.addCleanup(speaker.shutdown)
        speaker.alert_silence_seconds=0
        speaker._synthesize=lambda text,revision:text.encode()
        began=threading.Event();finished=threading.Event();played=[];attempts=[0]
        def play(audio,revision,alert):
            value=audio.decode()
            if value=='first' and attempts[0]==0:
                attempts[0]+=1;began.set()
                self.assertTrue(speaker._preempt.wait(1))
                speaker._interrupted=True;return False
            played.append(value)
            if value=='second':finished.set()
            return True
        speaker._play_audio=play
        self.assertTrue(speaker.enqueue('first'));self.assertTrue(speaker.enqueue('second'))
        self.assertTrue(began.wait(1))
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'alert.wav';path.write_bytes(b'alarm')
            self.assertTrue(speaker.enqueue_alert(path=path))
            self.assertTrue(finished.wait(2))
        self.assertEqual(played,['alarm','first','second'])
        self.assertEqual(speaker.failures,0)

    def test_cached_alarm_does_not_wait_for_pending_dialogue_synthesis(self):
        speaker=QueuedSpeaker(enabled=True,engine='piper');self.addCleanup(speaker.shutdown)
        began=threading.Event();release=threading.Event();heard=threading.Event()
        def synth(text,rev):began.set();release.wait(1);return b'dialogue'
        speaker._synthesize=synth
        speaker._play_audio=lambda audio,rev,alert:heard.set() or True
        speaker.enqueue('pending');self.assertTrue(began.wait(1))
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'a.wav';path.write_bytes(b'alarm')
            speaker.enqueue_alert(path=path);self.assertTrue(heard.wait(.5))
        release.set()

if __name__=='__main__':unittest.main()
