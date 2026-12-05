"""Exercise real conversation queue/IPC decisions without hardware or cloud."""
from pathlib import Path
import tempfile,threading,time,unittest
from types import SimpleNamespace
from unittest.mock import MagicMock
from core.config import Config
from app.services.local_dialog import ConversationService
from app.services.acceptance import AcceptanceControl
from app.services.conversation_policy import MODEL_IDENTITY_REPLY
from app.services.dialog_routing import preferred_backend,forbids_cloud

class ServiceUpgradeTest(unittest.TestCase):
    def service(self):
        folder=tempfile.TemporaryDirectory();self.addCleanup(folder.cleanup)
        cfg=Config();cfg.base_dir=Path(folder.name);cfg.tts.enabled=False
        app=SimpleNamespace(config=cfg,tts=MagicMock(),data=MagicMock(),log=MagicMock())
        service=ConversationService(app);service.client.prepare_asr=lambda:None
        return service

    def run_job(self,service,text,**kwargs):
        self.assertTrue(service.submit(text,**kwargs))
        worker=threading.Thread(target=service._work,daemon=True);worker.start()
        deadline=time.monotonic()+2
        while service._jobs.unfinished_tasks and time.monotonic()<deadline:time.sleep(.005)
        service._stop.set();worker.join(1)
        self.assertFalse(service._jobs.unfinished_tasks)
        return service.snapshot()

    def test_service_local_only_preempts_unconfigured_manual_api(self):
        service=self.service();service.client.api_status=lambda:(False,'unconfigured')
        service.client.stream=MagicMock(return_value='可以慢慢说。')
        state=self.run_job(service,'请只用本地回答，今天有点累。',route='api')
        self.assertEqual(service.client.stream.call_args.kwargs['route'],'local')
        self.assertEqual(state['answer'],'可以慢慢说。')

    def test_identity_in_api_image_mode_is_exact_and_never_loads_camera(self):
        service=self.service();service.client.stream=MagicMock(side_effect=AssertionError('No model for identity'))
        service._image=MagicMock(side_effect=AssertionError('No image for identity'))
        state=self.run_job(service,'你使用的什么模型？',route='api',with_image=True)
        self.assertEqual(state['answer'],MODEL_IDENTITY_REPLY)
        service.client.stream.assert_not_called();service._image.assert_not_called()

    def test_cancel_revokes_pending_api_confirmation(self):
        service=self.service();service.client.conversation_control('你使用的什么模型？')
        self.assertGreater(service.client._api_confirmation_until,time.monotonic())
        service.cancel();self.assertEqual(service.client._api_confirmation_until,0.)

    def test_api_alias_and_explicit_api_restriction_are_understood(self):
        self.assertEqual(preferred_backend('请用API回答这个问题'),'api')
        self.assertTrue(forbids_cloud('请不要用API回答这个问题'))
        self.assertEqual(preferred_backend('请不要用API回答这个问题'),'local')

    def test_private_ipc_rejects_invalid_submit_and_does_not_start_tracking(self):
        endpoint=AcceptanceControl.__new__(AcceptanceControl)
        endpoint.app=SimpleNamespace(dialog=MagicMock(),control=MagicMock())
        for request in ({'op':'dialog_submit','text':''},{'op':'dialog_submit','text':True},
                        {'op':'dialog_submit','text':'x','route':'shell'},
                        {'op':'dialog_listen','enabled':'true'}):
            with self.assertRaises(ValueError):endpoint.dispatch(request)
        endpoint.app.control.start_tracking.assert_not_called()

if __name__=='__main__':unittest.main()
