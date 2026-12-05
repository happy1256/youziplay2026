"""Prevent endless recordings after USB startup zeros or changing fan noise."""
from types import SimpleNamespace
import unittest
import numpy as np
from app.services.speech_frontend import SpeechFrontEnd
from app.services.acceptance import AcceptanceControl


class FrontEndTests(unittest.TestCase):
    def setUp(self):
        self.front=SpeechFrontEnd();self.rng=np.random.RandomState(24)
        self.tick=0

    def noise(self,db=-43.,count=1):
        rows=[]
        for _ in range(count):
            pcm=np.clip(self.rng.normal(0,32768*10**(db/20.),1600),-32767,32767).astype('<i2').tobytes()
            rows.append(self.front.process(pcm)[1])
        return rows

    def test_initial_silence_does_not_pin_the_floor_below_stationary_room_noise(self):
        for _ in range(10):self.front.process(b'\0\0'*1600)
        rows=self.noise(-43,45)
        self.assertLess(sum(row['voice_active'] for row in rows[-15:]),2)
        self.assertGreater(rows[-1]['noise_dbfs'],-47.)
        self.assertLess(rows[-1]['snr_db'],3.)

    def test_a_later_increase_in_steady_background_noise_can_be_relearned(self):
        self.noise(-60,30)
        rows=self.noise(-40,45)
        self.assertFalse(rows[-1]['voice_active'])
        self.assertGreater(rows[-1]['noise_dbfs'],-44.)

    def test_usb_hiss_with_slow_gain_variation_does_not_keep_recording_forever(self):
        for _ in range(10):self.front.process(b'\0\0'*1600)
        rows=[]
        for block in range(100):
            t=(np.arange(1600)+block*1600)/16000.
            gain=10**((3*np.sin(2*np.pi*.8*t))/20.)
            noise=self.rng.normal(0,230,1600)*gain
            _,info=self.front.process(noise.astype('<i2').tobytes());rows.append(info)
        self.assertLess(sum(x['voice_active'] for x in rows[-50:]),10)
        self.assertGreater(rows[-1]['noise_dbfs'],-48.)

    def test_quiet_modulated_speech_stays_detectable_over_the_learned_floor(self):
        self.noise(-58,35);rows=[]
        for block in range(60):
            t=(np.arange(1600)+block*1600)/16000.
            envelope=.35+.65*(.5+.5*np.sin(2*np.pi*4*t))
            speech=550*envelope*np.sin(2*np.pi*350*t)
            signal=speech+self.rng.normal(0,42,1600)
            pcm=np.clip(signal,-32767,32767).astype('<i2').tobytes()
            enhanced,info=self.front.process(pcm);rows.append(info)
            self.assertLessEqual(np.abs(np.frombuffer(enhanced,dtype='<i2').astype(np.int32)).max(),30000)
        self.assertGreater(sum(row['voice_active'] for row in rows),50)
        self.assertLess(rows[-1]['noise_dbfs'],-53.)
        self.assertGreater(rows[-1]['gain_db'],0.)

    def test_digital_silence_is_not_boosted_or_marked_as_speech(self):
        for _ in range(30):
            pcm,info=self.front.process(b'\0\0'*1600)
            self.assertEqual(pcm,b'\0\0'*1600);self.assertFalse(info['voice_active'])

    def test_diagnostic_status_reuses_existing_audio_level_and_does_not_start_a_device(self):
        endpoint=AcceptanceControl.__new__(AcceptanceControl)
        endpoint.app=SimpleNamespace(audio_level=lambda:{'dbfs':-43.,'noise_dbfs':-43.,'voice_active':False},
            tts=SimpleNamespace(busy=False),dialog=SimpleNamespace(snapshot=lambda:{'stage':'待命'},
                client=SimpleNamespace(last_metrics={},history=[]),_jobs=SimpleNamespace(unfinished_tasks=0)))
        result=endpoint.dispatch({'op':'dialog_status'})
        self.assertEqual(result['audio']['noise_dbfs'],-43.)
        self.assertFalse(result['audio']['voice_active']);self.assertFalse(result['tts_busy'])


if __name__=='__main__':unittest.main()
