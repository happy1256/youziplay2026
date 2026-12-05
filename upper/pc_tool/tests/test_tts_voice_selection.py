"""Voice selection, revision cancellation and cache isolation without real audio."""
import json
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from core.config import Config
from app.services.alert_audio import AlertAudioCache
from app.services.dialog_audio import DialogAudioCache
from app.services.tts_local import QueuedSpeaker


WAV = b'RIFF' + b'0'*1200


class Response:
    def __init__(self, data=WAV):self.data=data
    def __enter__(self):return self
    def __exit__(self,*args):pass
    def read(self):return self.data


class CacheSpeaker:
    def __init__(self):
        self.engine='piper';self.voice='cmn';self.speed=165;self.volume=60
        self.piper_endpoint='http://127.0.0.1:8179';self.piper_length_scale=2.3
        self.piper_voice='auto';self.piper_speaker_id=0
        self.rvc_enabled=False;self.rvc_endpoint='';self._revision=0
        self._lock=threading.RLock();self.busy=False
        self._synthesize=Mock(return_value=WAV)
        self.enqueue_file=Mock(return_value=True);self.enqueue=Mock(return_value=True)
        self.enqueue_alert=Mock(return_value=True)


class VoiceSelectionTest(unittest.TestCase):
    def speaker(self, **options):
        settings=dict(enabled=False,engine='piper');settings.update(options)
        speaker=QueuedSpeaker(**settings);self.addCleanup(speaker.shutdown)
        return speaker

    def test_piper_post_contains_selected_voice_speaker_and_unmodified_speed(self):
        speaker=self.speaker(piper_voice='zh_CN-test-medium',piper_speaker_id=4,
                             piper_length_scale=2.3,volume=60)
        with tempfile.TemporaryDirectory() as tmp, \
             patch('app.services.tts_local.urllib.request.urlopen',return_value=Response()) as call:
            path=Path(tmp)/'sample.wav'
            self.assertTrue(speaker._piper(path,'你好',speaker._revision))
        request=call.call_args.args[0];payload=json.loads(request.data)
        self.assertEqual(request.full_url,'http://127.0.0.1:8179/synthesize')
        self.assertEqual(payload,dict(text='你好',language='zh',voice='zh_CN-test-medium',
                                     speaker_id=4,length_scale=2.3,volume=.6))

    def test_auto_request_keeps_english_language_routing(self):
        speaker=self.speaker()
        with tempfile.TemporaryDirectory() as tmp, \
             patch('app.services.tts_local.urllib.request.urlopen',return_value=Response()) as call:
            speaker._piper(Path(tmp)/'sample.wav','Hello',speaker._revision)
        payload=json.loads(call.call_args.args[0].data)
        self.assertEqual(payload['voice'],'auto');self.assertEqual(payload['speaker_id'],0)
        self.assertEqual(payload['language'],'en')

    def test_voice_catalog_returns_documented_dictionary_and_accepts_legacy_list(self):
        speaker=self.speaker()
        voices=[dict(id='zh-test',name='Test',language='zh',speakers=[dict(id=2,name='Second')])]
        for result in (dict(voices=voices,default_voices={'zh':'zh-test'}),voices):
            with patch('app.services.tts_local.urllib.request.urlopen',return_value=Response(json.dumps(result).encode())) as call:
                catalog=speaker.voice_catalog()
            self.assertEqual(catalog['voices'],voices)
            self.assertIn('default_voices',catalog)
            self.assertEqual(call.call_args.args[0].get_method(),'GET')
            self.assertTrue(call.call_args.args[0].full_url.endswith('/voices'))

    def test_invalid_catalog_is_reported(self):
        speaker=self.speaker()
        with patch('app.services.tts_local.urllib.request.urlopen',return_value=Response(b'{"voices":{}}')):
            with self.assertRaisesRegex(ValueError,'目录格式'):speaker.voice_catalog()

    def test_explicit_voice_failure_never_uses_espeak(self):
        speaker=self.speaker(piper_voice='selected')
        with patch.object(speaker,'_piper',side_effect=OSError('voice unavailable')), \
             patch('app.services.tts_local.shutil.which') as detect, \
             patch.object(speaker,'_execute') as execute:
            with self.assertRaisesRegex(OSError,'unavailable'):
                speaker._synthesize('你好',speaker._revision)
        detect.assert_not_called();execute.assert_not_called()

    def test_auto_chinese_fallback_uses_cmn_instead_of_piper_model_name(self):
        speaker=self.speaker(voice='huayan',piper_voice='auto')
        def execute(command,*args):
            self.assertEqual(command[command.index('-v')+1],'cmn')
            Path(command[command.index('-w')+1]).write_bytes(WAV)
            return True
        with patch.object(speaker,'_piper',side_effect=OSError()), \
             patch('app.services.tts_local.shutil.which',return_value='espeak-ng'), \
             patch.object(speaker,'_execute',side_effect=execute):
            self.assertEqual(speaker._synthesize('你好',speaker._revision),WAV)

    def test_changed_config_cancels_old_inflight_and_pending_audio(self):
        speaker=self.speaker(enabled=True)
        entered=threading.Event();release=threading.Event();heard=threading.Event();played=[]
        def synth(text,revision):
            if text=='old':entered.set();release.wait(2)
            return text.encode()
        def play(audio,*args):played.append(audio);heard.set();return True
        speaker._synthesize=synth;speaker._play_audio=play
        try:
            speaker.enqueue('old');self.assertTrue(entered.wait(1))
            speaker.enqueue('also old')
            revision=speaker._revision
            with patch('app.services.tts_local.urllib.request.urlopen') as http:
                speaker.apply_config(SimpleNamespace(enabled=True,engine='piper',
                    piper_voice='new-voice',piper_speaker_id=2,piper_length_scale=2.3))
            http.assert_not_called()
            self.assertEqual(speaker._revision,revision+1)
            self.assertTrue(speaker._queue.empty());self.assertIsNone(speaker._resume_job)
            self.assertEqual(speaker.piper_length_scale,2.3)
            self.assertIn('new-voice',speaker.status());self.assertNotIn('女声',speaker.status())
            self.assertTrue(speaker.enqueue('new'))
        finally:release.set()
        self.assertTrue(heard.wait(1));self.assertEqual(played,[b'new'])

    def test_stale_revision_does_not_make_network_request(self):
        speaker=self.speaker();revision=speaker._revision;speaker.stop()
        with patch('app.services.tts_local.urllib.request.urlopen') as call:
            self.assertEqual(speaker._synthesize('old',revision),b'')
            self.assertFalse(speaker._piper(Path('unused.wav'),'old',revision))
        call.assert_not_called()


class VoiceCacheTest(unittest.TestCase):
    def dialogue(self, root):
        config=Config();config.base_dir=Path(root)
        speaker=CacheSpeaker()
        return DialogAudioCache(config,speaker),speaker

    def test_dialogue_fingerprint_includes_voice_and_speaker(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache,speaker=self.dialogue(tmp)
            auto=cache.ensure('hello_zh')
            speaker.piper_voice='other';other=cache.ensure('hello_zh')
            speaker.piper_speaker_id=2;second=cache.ensure('hello_zh')
            self.assertEqual(len({auto,other,second}),3)
            self.assertTrue(all(path.is_file() for path in (auto,other,second)))
            self.assertTrue(cache.enqueue('hello_zh'))
            speaker.enqueue_file.assert_called_once_with(second)

    def test_dialogue_inflight_old_voice_cannot_populate_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache,speaker=self.dialogue(tmp);old=cache.path('hello_zh')
            def switched(*args):speaker.piper_voice='new';speaker._revision+=1;return WAV
            speaker._synthesize.side_effect=switched
            with self.assertRaisesRegex(RuntimeError,'已取消'):cache.ensure('hello_zh')
            self.assertFalse(old.exists());self.assertFalse(cache.path('hello_zh').exists())

    def test_alert_post_uses_selected_voice_and_speaker(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache=AlertAudioCache(Path(tmp),piper_voice='voice-selected',piper_speaker_id=3,length_scale=2.3)
            with patch('app.services.alert_audio.urllib.request.urlopen',return_value=Response()) as call:
                self.assertEqual(cache._synth('warning'),WAV)
            payload=json.loads(call.call_args.args[0].data)
            self.assertEqual(payload['voice'],'voice-selected');self.assertEqual(payload['speaker_id'],3)
            self.assertEqual(payload['length_scale'],2.3)

    def test_alert_cache_separates_voice_speaker_speed_and_endpoint(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache=AlertAudioCache(Path(tmp));cache._synth=Mock(return_value=WAV)
            paths=[cache.ensure(1,'warn')]
            self.assertEqual(cache.ensure(1,'warn'),paths[0]);self.assertEqual(cache._synth.call_count,1)
            for field,value in (('piper_voice','other'),('piper_speaker_id',2),('length_scale',2.3),('endpoint','http://other')):
                setattr(cache,field,value);paths.append(cache.ensure(1,'warn'))
            self.assertEqual(len(set(paths)),5)
            self.assertTrue(all(path.is_file() for path in paths))

    def test_alert_configuration_updates_do_not_synthesize(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache=AlertAudioCache(Path(tmp));cache._synth=Mock()
            cache.apply_config(SimpleNamespace(piper_voice='changed',piper_speaker_id=4,
                piper_length_scale=2.3,volume=80,engine='piper'))
            self.assertEqual(cache.piper_voice,'changed');self.assertEqual(cache.piper_speaker_id,4)
            self.assertEqual(cache.length_scale,2.3);self.assertEqual(cache.volume,.8)
            cache._synth.assert_not_called()

    def test_alert_old_inflight_result_is_discarded_after_config_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache=AlertAudioCache(Path(tmp))
            def synth(text):cache.apply_config(SimpleNamespace(piper_voice='new'));return WAV
            cache._synth=synth
            self.assertIsNone(cache.ensure(1,'warning'))
            self.assertEqual(cache._manifest,{})
            self.assertEqual(list(cache.dir.glob('*.wav')),[])

    def test_alert_does_not_enqueue_when_speaker_revision_changes_during_ensure(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache=AlertAudioCache(Path(tmp));speaker=CacheSpeaker()
            def ensure(*args):speaker._revision+=1;return Path(tmp)/'old.wav'
            cache.ensure=ensure
            self.assertFalse(cache.play(speaker,1,'warning'))
            speaker.enqueue_alert.assert_not_called();speaker.enqueue.assert_not_called()

    def test_alert_mismatched_cache_settings_use_current_live_speaker(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache=AlertAudioCache(Path(tmp));speaker=CacheSpeaker();speaker.piper_voice='new'
            cache._synth=Mock(return_value=WAV)
            self.assertTrue(cache.play(speaker,1,'warning'))
            speaker.enqueue_alert.assert_called_once_with(text='warning')

    def test_explicit_alert_voice_does_not_fall_back_to_espeak(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache=AlertAudioCache(Path(tmp),piper_voice='explicit')
            with patch('app.services.alert_audio.urllib.request.urlopen',side_effect=OSError('unavailable')), \
                 patch('app.services.alert_audio.shutil.which') as detect:
                with self.assertRaises(OSError):cache._synth('warning')
            detect.assert_not_called()


if __name__=='__main__':unittest.main()
