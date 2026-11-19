import hashlib,tempfile,unittest
from pathlib import Path
from unittest.mock import Mock,patch
from safety_yolov8.config import DEFAULTS
from safety_yolov8.detector import OmDetector

class ModelLockTest(unittest.TestCase):
    def test_tampered_model_is_rejected_before_importing_npu_runtime(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'best_fp16.om';path.write_bytes(b'tampered')
            cfg=dict(DEFAULTS,custom_sha256=hashlib.sha256(b'original').hexdigest())
            with self.assertRaisesRegex(ValueError,'SHA256 mismatch'):OmDetector(path,cfg,{})
            cfg['custom_sha256']=''
            with self.assertRaisesRegex(ValueError,'not pinned'):OmDetector(path,cfg,{})

if __name__=='__main__':unittest.main()
