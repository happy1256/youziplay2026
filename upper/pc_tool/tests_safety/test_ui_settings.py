import json,tempfile,unittest
from pathlib import Path
from safety_yolov8.ui_status import safety_badge
from app.ui.settings import save_safety_settings

class SafetyUITest(unittest.TestCase):
    def test_provider_is_reported_truthfully(self):
        self.assertIn('CPU就绪',safety_badge({'stage':'ready','providers':['CPUExecutionProvider']})[0])
        self.assertIn('NPU就绪',safety_badge({'stage':'ready','providers':['Ascend NPU']})[0])
        self.assertIn('降采样',safety_badge({'stage':'ready','stride':5})[0])
        self.assertFalse(safety_badge({'stage':'paused'})[1])

    def test_settings_preserve_unrelated_safety_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)/'safety_yolov8.json';p.write_text(json.dumps({'input_size':416,'confidence':.35}))
            save_safety_settings(tmp,{'confidence':.8,'enabled':False,'om_device_id':0,'backend':'om'})
            saved=json.loads(p.read_text());self.assertEqual(saved['input_size'],416)
            self.assertEqual(saved['confidence'],.8);self.assertFalse(saved['enabled'])

if __name__=='__main__':unittest.main()
