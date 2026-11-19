import json,sys,tempfile,threading,time,types,unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import numpy as np
from safety_yolov8 import attach_safety
from safety_yolov8.bridge import SafetyBridge,RenderHooks
from safety_yolov8.config import DEFAULTS
from safety_yolov8.ipc import atomic_json

class BridgeTest(unittest.TestCase):
    def test_simultaneous_gun_precedes_knife_and_cross_class_gap_is_enforced(self):
        with tempfile.TemporaryDirectory() as tmp:
            spoken=[];bridge=self.bridge(tmp,lambda text:spoken.append(text) or True)
            now=time.monotonic()
            for cid,name in ((1,'knife'),(0,'pistol')):
                atomic_json(Path(tmp)/'outbox'/('%s.json'%name),dict(event_id=name,class_id=cid,
                    class_name=name,phrase=name,captured_at=now))
            bridge._alerts(False);self.assertEqual(spoken,['pistol'])
            bridge._alerts(False);self.assertEqual(spoken,['pistol'])
            bridge._last_notice_at-=2.1
            bridge._alerts(False);self.assertEqual(spoken,['pistol','knife'])

    def test_event_id_is_inserted_once_even_when_outbox_is_replayed(self):
        from unittest.mock import Mock
        with tempfile.TemporaryDirectory() as tmp:
            bridge=self.bridge(tmp,lambda text:True)
            seen=set()
            data=SimpleNamespace(has_event=lambda key:key in seen,
                add_event=Mock(side_effect=lambda **kw:seen.add(kw['event_id']) or True))
            bridge.app.data=data
            self.event(tmp,event_id='one');bridge._alerts(False)
            self.event(tmp,event_id='one');bridge._alerts(False)
            data.add_event.assert_called_once()
            self.assertEqual(data.add_event.call_args.kwargs['kind'],'weapon')

    def bridge(self,folder,enqueue):
        bridge=SafetyBridge.__new__(SafetyBridge);bridge.cfg=dict(DEFAULTS);bridge.folder=Path(folder)
        (bridge.folder/'outbox').mkdir();bridge.lock=threading.Lock();bridge.state={}
        bridge.app=SimpleNamespace(tts=SimpleNamespace(enqueue=enqueue,busy=False))
        return bridge
    def event(self,folder,event_id='test',age=.1):
        atomic_json(Path(folder)/'outbox'/('test.json'),dict(event_id=event_id,class_id=43,
            phrase='疑似刀具，请注意安全。',captured_at=time.monotonic()-age))
    def test_existing_tts_queue_is_reused_without_creating_an_audio_channel(self):
        with tempfile.TemporaryDirectory() as tmp:
            spoken=[];bridge=self.bridge(tmp,lambda text:spoken.append(text) or True);self.event(tmp)
            bridge._alerts(False);bridge._alerts(False)
            self.assertEqual(spoken,['疑似刀具，请注意安全。'])
    def test_busy_full_or_expired_alerts_do_not_block_face_or_speak_stale_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            spoken=[];bridge=self.bridge(tmp,lambda text:False);self.event(tmp)
            bridge._alerts(False);self.assertTrue((Path(tmp)/'outbox/test.json').exists())
            bridge.app.tts.enqueue=lambda text:spoken.append(text) or True
            self.event(tmp,age=100);bridge._alerts(False);self.assertEqual(spoken,[])
    def test_import_or_initialization_error_returns_disabled_handle(self):
        with self.assertLogs('guard.safety',level='ERROR'),patch('safety_yolov8.bridge.SafetyBridge',side_effect=RuntimeError('dependency failure')):
            result=attach_safety(SimpleNamespace())
        self.assertEqual(result.status()['stage'],'disabled');result.close()
    def test_render_hook_preserves_original_face_renderer_even_on_overlay_error(self):
        seen=[]
        class Renderer:
            def __init__(self,cfg):self.cfg=cfg;self.last_plan=object()
            def _blit(self,picture):seen.append('face');return True
        original=Renderer._blit;ui=SimpleNamespace()
        class Stub:
            app=SimpleNamespace(config=SimpleNamespace(ui=ui))
            def draw(self,*args):seen.append('safety');raise RuntimeError('bad optional overlay')
        bridge=Stub()
        with patch.dict(sys.modules,{'app.ui.base':SimpleNamespace(PreviewRenderer=Renderer)}):
            RenderHooks.attach(bridge)
            with self.assertLogs('guard.safety',level='ERROR'):
                self.assertTrue(Renderer(ui)._blit(np.zeros((10,10,3),np.uint8)))
            RenderHooks.detach(bridge)
        self.assertEqual(seen,['safety','face']);self.assertIs(Renderer._blit,original)

if __name__=='__main__':unittest.main()
