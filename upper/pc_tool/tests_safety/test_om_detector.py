import hashlib,os,sys,tempfile,unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock,patch
import numpy as np
from safety_yolov8.config import DEFAULTS
from safety_yolov8.detector import OmDetector
from safety_yolov8.cann import cann_env
from safety_yolov8.provision import prepare_model

class OmDetectorTest(unittest.TestCase):
    def test_mock_session_decodes_two_classes_and_maps_letterbox_coordinates(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);path=root/'test.om';path.write_bytes(b'fake-om')
            (root/'labels.txt').write_text('pistol\nknife\n',encoding='utf-8')
            cfg=dict(DEFAULTS,_root=tmp,labels_file='labels.txt',custom_sha256=hashlib.sha256(b'fake-om').hexdigest())
            raw=np.zeros((1,6,8400),np.float32)
            raw[0,:,0]=[160,200,80,100,.9,.01]
            raw[0,:,1]=[400,380,60,120,.01,.92]
            factory=Mock(return_value=SimpleNamespace(infer=lambda inputs:[raw]))
            modules={name:SimpleNamespace() for name in ('ais_bench','ais_bench.infer')}
            modules['ais_bench.infer.interface']=SimpleNamespace(InferSession=factory)
            classes={0:{'model_name':'pistol','display_name':'疑似枪械'},1:{'model_name':'knife','display_name':'疑似刀具'}}
            with patch.dict(sys.modules,modules),patch('safety_yolov8.detector.os.environ',{}):
                detector=OmDetector(path,cfg,classes)
                result=detector.predict(np.zeros((480,640,3),np.uint8))
            mapped={row['class_id']:row for row in result}
            self.assertEqual(set(mapped),{0,1})
            np.testing.assert_allclose(mapped[0]['box'],[120,70,200,170])
            np.testing.assert_allclose(mapped[1]['box'],[370,240,430,360])
            factory.assert_called_once_with(device_id=0,model_path=str(path))
            self.assertEqual(OmDetector._load_names(cfg,path),{0:'pistol',1:'knife'})
            self.assertEqual(prepare_model(dict(cfg,weights=str(path)),lambda *a:None),path)

    def test_clean_environment_receives_cann_paths_without_overwriting_custom_values(self):
        with patch('safety_yolov8.cann.toolkit_home',return_value='/mock/cann'):
            env=cann_env({})
            for key in ('LD_LIBRARY_PATH','PYTHONPATH','ASCEND_TOOLKIT_HOME','ASCEND_HOME_PATH',
                        'ASCEND_OPP_PATH','ASCEND_AICPU_PATH'):
                self.assertTrue(env[key],key)
            self.assertIn('/mock/cann/lib64',env['LD_LIBRARY_PATH'])
            self.assertEqual(cann_env({'ASCEND_OPP_PATH':'/custom'})['ASCEND_OPP_PATH'],'/custom')

if __name__=='__main__':unittest.main()
