#!/usr/bin/env python3
"""Convert a trusted custom YOLOv8 .pt using the official SDK in the safety env."""
import argparse,json,os,pathlib,subprocess,sys,uuid
ROOT=pathlib.Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))
os.environ.update(OMP_NUM_THREADS='2',OPENBLAS_NUM_THREADS='2',MKL_NUM_THREADS='2')
from safety_yolov8.config import load_config,DEFAULTS

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('weights',type=pathlib.Path)
    p.add_argument('--size',type=int,default=640);a=p.parse_args()
    cfg=load_config(ROOT);cfg['input_size']=a.size;cfg['weights']=str(a.weights.resolve());cfg['prefer_onnx']=True
    if a.weights.suffix.lower()!='.pt' or not a.weights.is_file():raise ValueError('Provide a trusted .pt checkpoint')
    path=ROOT/'logs'/('safety-export-'+uuid.uuid4().hex+'.json');path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps({k:cfg[k] for k in DEFAULTS}),encoding='utf-8')
    try:subprocess.run([sys.executable,str(ROOT/'scripts/safety_deploy.py'),'--root',str(ROOT),'--config',str(path)],check=True)
    finally:path.unlink(missing_ok=True)
