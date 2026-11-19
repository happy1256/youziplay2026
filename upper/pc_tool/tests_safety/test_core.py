import json,os,tempfile,time,unittest
from pathlib import Path
from unittest.mock import patch
import numpy as np
from safety_yolov8.config import DEFAULTS,load_config,load_classes
from safety_yolov8.policy import LoadSampler,Confirmations
from safety_yolov8.detector import decode,letterbox,OnnxDetector,validate_classes
from safety_yolov8.provision import download,digest,prepare_model

ROOT=Path(__file__).resolve().parents[1]

def detection(box=(20.,20.,100.,120.),cls=43,score=.9):
    return dict(class_id=cls,class_name='knife',display_name='疑似刀具',confidence=score,box=list(box))

class SamplingTest(unittest.TestCase):
    def setUp(self):self.c=dict(DEFAULTS)
    def test_exact_cpu_bands_and_pause_hysteresis(self):
        p=LoadSampler(self.c)
        self.assertEqual(p.choose(.49,now=1),3);self.assertEqual(p.choose(.5,now=2),5)
        self.assertEqual(p.choose(.75,now=3),5);self.assertEqual(p.choose(.76,now=4),10)
        self.assertEqual(p.choose(.90,now=5),10);self.assertIsNone(p.choose(.91,now=6))
        self.assertIsNone(p.choose(.86,now=7));self.assertEqual(p.choose(.8,now=8),10)
    def test_unique_exposures_max_fps_and_repeated_frame(self):
        p=LoadSampler(self.c);p.choose(None,now=0)
        offered=[]
        for i in range(12):
            if p.offer(i,cpu=None,now=i*.1):offered.append(i);p.sent(i*.1)
        self.assertEqual(offered,[4,9])
        self.assertFalse(p.offer(11,cpu=None,now=3))
    def test_face_regression_pauses_safety_without_mutating_face_settings(self):
        p=LoadSampler(self.c);face={'faces':1,'analyzed_frames':20,'detect_fps':10.,'detect_ms':100.}
        p.choose(.4,face,0)
        for i in range(3):p.choose(.4,dict(face,detect_fps=8.,analyzed_frames=21+i),i+.1)
        self.assertEqual(p.reason,'protecting_face_latency');self.assertEqual(face['detect_fps'],10.)
    def test_repeated_analyzer_telemetry_does_not_accumulate_regression_votes(self):
        p=LoadSampler(self.c);face={'faces':1,'analyzed_frames':20,'detect_fps':10.,'detect_ms':100.}
        p.choose(.4,face,0)
        for i in range(12):p.choose(.4,dict(face,detect_fps=8.,analyzed_frames=21),i*.01)
        self.assertEqual(p.reason,'sampling');self.assertEqual(p.face_bad_count,1)

class ConfirmationTest(unittest.TestCase):
    def setUp(self):self.c=dict(DEFAULTS);self.p=Confirmations(self.c)
    def test_three_different_inference_frames_and_same_object(self):
        self.assertEqual(self.p.update([detection()],1,1.,1.),[])
        self.assertEqual(self.p.update([detection()],1,1.,1.1),[])
        self.assertEqual(self.p.update([detection()],2,1.5,1.5),[])
        self.assertEqual(len(self.p.update([detection()],3,2.,2.)),1)
    def test_moving_between_unrelated_knives_does_not_confirm(self):
        for i in range(5):self.assertEqual(self.p.update([detection((i*200,0,i*200+80,80))],i,i*.5,i*.5),[])
    def test_miss_and_stale_exposure_reset_evidence(self):
        self.p.update([detection()],1,1.,1.);self.p.update([],2,1.5,1.5)
        self.assertEqual(self.p.update([detection()],3,2.,2.),[])
        self.assertEqual(self.p.update([detection()],4,10.,10.),[])
    def test_per_class_cooldown_and_expiry(self):
        events=[]
        for i in range(40):events+=self.p.update([detection()],i,i*.5,i*.5)
        self.assertEqual(len(events),2)
        self.assertGreaterEqual(events[1]['captured_at']-events[0]['captured_at'],15.)

class DecodeTest(unittest.TestCase):
    def setUp(self):self.cfg=dict(DEFAULTS);self.names={i:'class-%d'%i for i in range(80)};self.names[43]='knife'
    def classes(self):return {43:{'model_name':'knife','display_name':'疑似刀具'}}
    def test_letterbox_and_coordinates_back_to_original(self):
        image=np.zeros((360,640,3),np.uint8);out,ratio,left,top=letterbox(image,(640,640))
        self.assertEqual(out.shape,(640,640,3));self.assertEqual((ratio,left,top),(1.,0,140))
        raw=np.zeros((1,84,2),np.float32);raw[0,:4,0]=[100,240,40,60];raw[0,47,0]=.9
        result=decode(raw,self.names,self.classes(),image.shape,ratio,left,top,self.cfg)
        self.assertEqual(result[0]['class_id'],43);self.assertEqual(result[0]['box'],[80.,70.,120.,130.])
    def test_nms_confidence_filters_nan_and_non_risk_classes(self):
        raw=np.zeros((1,84,4),np.float32)
        raw[0,:4,:]=np.array([[100,100,100,100],[100,100,100,100],[80,80,80,80],[80,80,80,80]])
        raw[0,47,:]=[.9,.8,.2,np.nan]
        self.assertEqual(len(decode(raw,self.names,self.classes(),(640,640,3),1,0,0,self.cfg)),1)
    def test_custom_one_class_and_two_class_raw_heads(self):
        for nc in (1,2):
            raw=np.zeros((1,4+nc,10),np.float32);raw[0,:4,0]=[50,50,20,20];raw[0,4,0]=.95
            names={i:'knife' if i==0 else 'fire' for i in range(nc)}
            found=decode(raw,names,{0:{'display_name':'疑似刀具'}},(100,100,3),1,0,0,self.cfg)
            self.assertEqual(len(found),1);self.assertEqual(found[0]['class_id'],0)
    def test_mismatched_labels_do_not_invent_trained_fire_class(self):
        with self.assertRaises(ValueError):validate_classes(self.names,{0:{'model_name':'fire'}},True)
        with self.assertRaises(ValueError):validate_classes(self.names,{80:{'model_name':'fire'}},False)
    def test_static_or_dynamic_input_metadata_real_model(self):
        cfg=dict(DEFAULTS,_root=str(ROOT),weights='safety_yolov8/assets/yolov8n.onnx')
        if not (ROOT/cfg['weights']).is_file():self.skipTest('Official ONNX fixture is not present in this source-only checkout')
        classes=self.classes();model=OnnxDetector(ROOT/cfg['weights'],cfg,classes)
        self.assertEqual(model.size,(640,640));self.assertEqual(model.predict(np.zeros((480,640,3),np.uint8)),[])
        smaller=dict(cfg,input_size=416);model=OnnxDetector(ROOT/cfg['weights'],smaller,classes)
        self.assertEqual(model.size,(416,416));self.assertEqual(model.predict(np.zeros((480,640,3),np.uint8)),[])

class ConfigAndDownloadTest(unittest.TestCase):
    def test_invalid_quota_cannot_exceed_30_percent(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);(root/'safety_yolov8.json').write_text('{"safety_cpu_fraction":0.5}')
            with self.assertRaises(ValueError):load_config(root)
    def test_missing_class_file_is_visible_error_not_default_fake_labels(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg=load_config(tmp)
            with self.assertRaises(FileNotFoundError):load_classes(cfg)
    def test_corrupt_download_never_activates_file_and_verified_cache_needs_no_network(self):
        import hashlib,io
        class Reply(io.BytesIO):
            def __enter__(self):return self
            def __exit__(self,*args):self.close()
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'model.pt';expected=hashlib.sha256(b'valid').hexdigest()
            with patch('urllib.request.urlopen',side_effect=lambda *a,**k:Reply(b'broken')):
                with self.assertRaises(RuntimeError):download(path,['https://example.invalid/model'],expected)
            self.assertFalse(path.exists())
            path.write_bytes(b'valid')
            with patch('urllib.request.urlopen',side_effect=AssertionError('network must not be used')):
                self.assertEqual(download(path,[],expected),path)

if __name__=='__main__':unittest.main()
