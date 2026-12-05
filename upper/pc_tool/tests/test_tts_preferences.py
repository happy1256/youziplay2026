import json,threading,tempfile,unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock,patch
from core.config import Config
from app.services.tts_preferences import apply_tts_preferences,rate_to_length_scale,length_scale_to_rate
from app.ui.voice import VoicePage

class PreferencesTest(unittest.TestCase):
    def test_slider_speed_increases_as_piper_duration_scale_decreases(self):
        self.assertEqual(rate_to_length_scale(.4),2.5)
        self.assertEqual(rate_to_length_scale(2.),.5)
        self.assertEqual(rate_to_length_scale(1.),1.)
        self.assertAlmostEqual(rate_to_length_scale(length_scale_to_rate(2.3)),2.3)
        for value in (0,-1,.3,2.1,float('nan'),float('inf')):
            with self.assertRaises(ValueError):rate_to_length_scale(value)

    def test_save_preserves_other_settings_and_only_hot_applies_audio(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg=Config();cfg.path=Path(tmp)/'config.json';cfg.base_dir=Path(tmp);cfg.save()
            data=json.loads(cfg.path.read_text(encoding='utf-8'));data['camera']['device']='user-camera'
            data['future_section']={'keep':'yes'};cfg.path.write_text(json.dumps(data),encoding='utf-8')
            app=SimpleNamespace(config=cfg,tts=Mock(),alerts=Mock(),camera=Mock(),control=Mock())
            result=apply_tts_preferences(app,1.5,'zh_CN-test-medium',4)
            saved=json.loads(cfg.path.read_text(encoding='utf-8'))
            self.assertEqual(saved['camera']['device'],'user-camera')
            self.assertEqual(saved['future_section'],{'keep':'yes'})
            self.assertAlmostEqual(saved['tts']['piper_length_scale'],2/3)
            self.assertEqual(saved['tts']['piper_voice'],'zh_CN-test-medium')
            self.assertEqual(saved['tts']['piper_speaker_id'],4)
            self.assertIs(app.config.tts,result);app.tts.apply_config.assert_called_once_with(result)
            app.alerts.apply_config.assert_called_once_with(result)
            self.assertEqual(app.camera.mock_calls,[]);self.assertEqual(app.control.mock_calls,[])

    def test_invalid_preferences_fail_before_saving_or_applying(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg=Config();cfg.path=Path(tmp)/'config.json';cfg.save();before=cfg.path.read_bytes()
            app=SimpleNamespace(config=cfg,tts=Mock(),alerts=Mock())
            with self.assertRaises(ValueError):apply_tts_preferences(app,float('nan'))
            with self.assertRaises(ValueError):apply_tts_preferences(app,1.,'../../other',0)
            self.assertEqual(cfg.path.read_bytes(),before);app.tts.apply_config.assert_not_called()

    def test_pending_changes_use_single_latest_slot_and_preview_after_apply(self):
        page=VoicePage.__new__(VoicePage);page._tts_lock=threading.Lock()
        page._tts_pending=None;page._tts_worker_running=False;page._tts_generation=0
        page._voice_items=[{'id':'zh-one'}];page._speaker_items=[{'id':2}]
        page.tts_voice_combo=SimpleNamespace(current=lambda:0)
        page.tts_speaker_combo=SimpleNamespace(current=lambda:0)
        rate=[.5];page.tts_rate=SimpleNamespace(get=lambda:rate[0])
        page.app=SimpleNamespace(_closing=False,tts=Mock());page.app.tts.say.return_value=True
        with patch('app.ui.voice.threading.Thread') as thread:
            page._queue_tts_apply();rate[0]=1.5;page._queue_tts_apply(preview=True)
            self.assertEqual(thread.call_count,1)
        with patch('app.ui.voice.apply_tts_preferences') as apply:
            page._apply_tts_pending()
        apply.assert_called_once_with(page.app,1.5,'zh-one',2)
        page.app.tts.say.assert_called_once();self.assertFalse(page._tts_worker_running)

if __name__=='__main__':unittest.main()
