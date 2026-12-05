"""Repeated business speech uses bounded WAV reuse without new playback owners."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock,patch
import io,tempfile,threading,time,unittest,wave

from app.services.tts_local import QueuedSpeaker
from app.services.dialog_audio import DialogAudioCache
from core.config import Config


def wav(value=250,frames=800):
    import struct
    out=io.BytesIO()
    with wave.open(out,'wb') as stream:
        stream.setnchannels(1);stream.setsampwidth(2);stream.setframerate(16000)
        stream.writeframes(struct.pack('<h',value)*frames)
    return out.getvalue()


class DynamicSpeechCacheTest(unittest.TestCase):
    def speaker(self,**options):
        voice=QueuedSpeaker(enabled=True,engine='piper',**options)
        self.addCleanup(voice.shutdown)
        return voice

    def test_repeated_complete_text_and_clauses_reuse_audio_in_the_real_queue(self):
        voice=self.speaker();played=[];done=threading.Event();audio=wav()
        def piper(path,text,revision):path.write_bytes(audio);return True
        def play(data,*args):
            played.append(data)
            if len(played)==2:done.set()
            return True
        voice._play_audio=play
        with patch.object(voice,'_piper',side_effect=piper) as request:
            self.assertTrue(voice.enqueue('在册人员共4位。'))
            deadline=time.monotonic()+1
            while voice.busy and time.monotonic()<deadline:time.sleep(.005)
            self.assertTrue(voice.enqueue('在册人员共4位。'))
            self.assertTrue(done.wait(1))
        self.assertEqual(request.call_count,1);self.assertEqual(played,[audio,audio])
        self.assertGreaterEqual(voice.cache_status()['hits'],1)

    def test_voice_speaker_speed_volume_and_rvc_settings_separate_cached_audio(self):
        voice=self.speaker();voice._render_uncached=Mock(return_value=(wav(),True))
        revision=voice._revision
        voice._synthesize('已到4人。',revision)
        voice._synthesize('已到4人。',revision)
        self.assertEqual(voice._render_uncached.call_count,1)
        for key,value in (('piper_voice','another'),('piper_speaker_id',3),('piper_length_scale',1.7),
                          ('speed',180),('volume',70),('rvc_enabled',True),('rvc_endpoint','http://other'),
                          ('piper_endpoint','http://changed')):
            setattr(voice,key,value)
            voice._synthesize('已到4人。',revision)
        self.assertEqual(voice._render_uncached.call_count,9)
        self.assertEqual(voice.cache_status()['entries'],9)

    def test_changed_database_numbers_require_new_audio_while_repeated_numbers_reuse_it(self):
        voice=self.speaker()
        def render(text,revision):return wav(400 if '4' in text else 500),True
        voice._render_uncached=Mock(side_effect=render)
        self.assertEqual(voice._synthesize('当前已到4人。',voice._revision),wav(400))
        self.assertEqual(voice._synthesize('当前已到5人。',voice._revision),wav(500))
        self.assertEqual(voice._synthesize('当前已到4人。',voice._revision),wav(400))
        self.assertEqual(voice._render_uncached.call_count,2)

    def test_lru_limits_both_entry_count_and_byte_count(self):
        voice=self.speaker(audio_cache_entries=2);voice._render_uncached=Mock(return_value=(wav(),True))
        for text in ('A','B','A','C','B'):voice._synthesize(text,voice._revision)
        self.assertEqual(voice._render_uncached.call_count,4)
        self.assertEqual(voice.cache_status()['entries'],2)
        small=self.speaker(audio_cache_entries=8,audio_cache_bytes=len(wav())+5)
        small._render_uncached=Mock(return_value=(wav(),True))
        for text in ('A','B'):small._synthesize(text,small._revision)
        self.assertEqual(small.cache_status()['entries'],1)
        self.assertLessEqual(small.cache_status()['bytes'],small.cache_status()['max_bytes'])

    def test_corrupt_or_oversized_cache_items_fall_back_to_normal_rendering(self):
        voice=self.speaker();voice._render_uncached=Mock(return_value=(wav(),True))
        voice._synthesize('same',voice._revision)
        key=voice._audio_key('same');voice._audio_cache[key]=b'corrupt'
        self.assertEqual(voice._synthesize('same',voice._revision),wav())
        self.assertEqual(voice._render_uncached.call_count,2)
        small=self.speaker(audio_cache_bytes=1200);small._render_uncached=Mock(return_value=(wav(),True))
        self.assertEqual(small._synthesize('large',small._revision),wav())
        self.assertEqual(small.cache_status()['entries'],0)

    def test_concurrent_same_text_is_rendered_once(self):
        voice=self.speaker();began=threading.Event();release=threading.Event()
        def render(text,revision):began.set();release.wait(2);return wav(),True
        voice._render_uncached=Mock(side_effect=render)
        with ThreadPoolExecutor(max_workers=2) as pool:
            first=pool.submit(voice._synthesize,'重复答复',voice._revision)
            self.assertTrue(began.wait(1))
            second=pool.submit(voice._synthesize,'重复答复',voice._revision)
            release.set()
            self.assertEqual(first.result(1),wav());self.assertEqual(second.result(1),wav())
        self.assertEqual(voice._render_uncached.call_count,1)
        self.assertEqual(voice.cache_status()['entries'],1)

    def test_config_change_discards_inflight_old_audio_and_stop_rejects_stale_hits(self):
        voice=self.speaker();began=threading.Event();release=threading.Event();result=[]
        def render(text,revision):began.set();release.wait(2);return wav(),True
        voice._render_uncached=render;old=voice._revision
        thread=threading.Thread(target=lambda:result.append(voice._synthesize('old',old)),daemon=True)
        thread.start();self.assertTrue(began.wait(1))
        voice.apply_config(SimpleNamespace(enabled=True,engine='piper',piper_voice='new'))
        release.set();thread.join(1)
        self.assertFalse(thread.is_alive());self.assertEqual(result,[b''])
        self.assertEqual(voice.cache_status()['entries'],0)
        voice._render_uncached=Mock(return_value=(wav(),True));revision=voice._revision
        self.assertEqual(voice._synthesize('new',revision),wav());voice.stop()
        self.assertEqual(voice._synthesize('new',revision),b'')
        self.assertEqual(voice._synthesize('new',voice._revision),wav())
        self.assertEqual(voice._render_uncached.call_count,1)

    def test_cached_answer_does_not_wait_behind_a_cancelled_http_synthesis(self):
        voice=self.speaker();voice._render_uncached=Mock(return_value=(wav(),True))
        voice._synthesize('已缓存答复',voice._revision)
        began=threading.Event();release=threading.Event();heard=threading.Event();played=[]
        def render(text,revision):began.set();release.wait(2);return wav(600),True
        def play(audio,*args):played.append(audio);heard.set();return True
        voice._render_uncached=render;voice._play_audio=play
        try:
            voice.enqueue('旧的网络请求');self.assertTrue(began.wait(1));voice.stop()
            self.assertTrue(voice.enqueue('已缓存答复'));self.assertTrue(heard.wait(.5))
            self.assertEqual(played,[wav()])
        finally:release.set()

    def test_rvc_fallback_audio_is_not_cached_as_the_selected_voice(self):
        voice=self.speaker(rvc_enabled=True)
        def piper(path,text,revision):path.write_bytes(wav());return True
        with patch.object(voice,'_piper',side_effect=piper) as request, \
             patch.object(voice,'_rvc',side_effect=OSError('temporarily unavailable')):
            self.assertEqual(voice._synthesize('请查看记录。',voice._revision),wav())
            self.assertEqual(voice._synthesize('请查看记录。',voice._revision),wav())
        self.assertEqual(request.call_count,2);self.assertEqual(voice.cache_status()['entries'],0)

    def test_cached_alarm_still_preempts_a_regular_cache_miss(self):
        voice=self.speaker();began=threading.Event();release=threading.Event();alarm=threading.Event()
        def render(text,revision):began.set();release.wait(2);return wav(),True
        voice._render_uncached=render
        voice._play_audio=lambda audio,revision,alert:alarm.set() or True if alert else True
        try:
            voice.enqueue('正在准备的回答');self.assertTrue(began.wait(1))
            with tempfile.TemporaryDirectory() as temp:
                path=Path(temp)/'alarm.wav';path.write_bytes(wav(500))
                voice.enqueue_alert(path=path);self.assertTrue(alarm.wait(.6))
        finally:release.set()

    def test_current_voice_warmup_is_once_silent_and_populates_the_same_cache(self):
        voice=self.speaker();voice._render_uncached=Mock(return_value=(wav(),True));voice._play_audio=Mock()
        future=voice.warm_current_voice();self.assertIsNotNone(future);self.assertTrue(future.result(1))
        self.assertEqual(voice._synthesize('我在呢，请说。',voice._revision),wav())
        self.assertIsNone(voice.warm_current_voice())
        self.assertEqual(voice._render_uncached.call_count,1);voice._play_audio.assert_not_called()

    def test_scheduled_warmup_yields_to_a_real_question_and_config_change_revokes_it(self):
        voice=self.speaker();occupied=threading.Event();release=threading.Event();played=threading.Event()
        def occupy():occupied.set();release.wait(2)
        voice._synthesizer.submit(occupy);self.assertTrue(occupied.wait(1))
        warm=voice.warm_current_voice();self.assertIsNotNone(warm)
        voice._render_uncached=Mock(return_value=(wav(),True));voice._play_audio=lambda *args:played.set() or True
        voice.enqueue('真实问题的回答');release.set()
        self.assertFalse(warm.result(1));self.assertTrue(played.wait(1))
        self.assertEqual(voice._render_uncached.call_args.args[0],'真实问题的回答')
        self.assertEqual(voice._render_uncached.call_count,1)
        deadline=time.monotonic()+1
        while voice.busy and time.monotonic()<deadline:time.sleep(.005)
        voice.stop();voice.apply_config(SimpleNamespace(enabled=True,engine='piper',piper_voice='new'))
        future=voice.warm_current_voice();self.assertTrue(future.result(1))
        self.assertEqual(voice._render_uncached.call_count,2)

    def test_startup_warms_live_piper_even_with_an_existing_preset_file(self):
        voice=self.speaker();voice._render_uncached=Mock(return_value=(wav(),True))
        with tempfile.TemporaryDirectory() as temp:
            cfg=Config();cfg.base_dir=Path(temp);cache=DialogAudioCache(cfg,voice)
            path=cache.path('wake_zh');path.parent.mkdir(parents=True);path.write_bytes(wav())
            cache.warm()
        self.assertEqual(voice._render_uncached.call_count,1)
        self.assertEqual(voice._render_uncached.call_args.args[0],'我在呢，请说。')


if __name__=='__main__':unittest.main()
