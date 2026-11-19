"""NPU inventory, health, and the actual feature backend are separate facts."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from core.config import VisionConfig
from app.services.vision import VisionService
from opi_host import vision_embedding as ve


class ComputeStatusTest(unittest.TestCase):
    def test_inventory_alarm_is_not_announced_as_healthy(self):
        inventory=SimpleNamespace(returncode=0, stdout='| 0 310B4 | Alarm | 81 |')
        with patch('subprocess.run',return_value=inventory), patch.object(ve,'_acl_module') as acl:
            available,message=ve.npu_status()
        self.assertFalse(available)
        self.assertIn('Alarm',message)
        acl.assert_not_called()

    def test_healthy_inventory_is_available(self):
        inventory=SimpleNamespace(returncode=0, stdout='| 0 310B4 | OK | 55 |')
        with patch('subprocess.run',return_value=inventory):
            self.assertTrue(ve.npu_status()[0])

    def test_actual_backend_does_not_depend_on_probe(self):
        for kind,model,expected in [('om',object(),True),('onnx-npu',object(),True),
                                    ('onnx',object(),False),('fallback',None,False)]:
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as tmp:
                cfg=VisionConfig(probe_npu=True)
                service=VisionService(cfg,Path(tmp))
                with patch.object(ve,'npu_status',return_value=(False,'Alarm')), \
                     patch.object(ve,'hog_reference_mean'), \
                     patch.object(ve,'load_model',return_value=(kind,model)):
                    service._load()
                self.assertTrue(service.ready)
                self.assertEqual(service.status()['npu_used'],expected)
                self.assertIn('Alarm',service.status()['npu_message'])
