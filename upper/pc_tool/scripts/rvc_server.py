#!/usr/bin/env python3
"""Loopback RVC service for the user-provided naxida v2/40k voice."""
from __future__ import annotations
import argparse,io,json,os,sys,tempfile,threading
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from pathlib import Path
import numpy as np

parser=argparse.ArgumentParser()
parser.add_argument('--host',default='127.0.0.1');parser.add_argument('--port',type=int,default=8180)
parser.add_argument('--rvc-root',required=True);parser.add_argument('--model',required=True);parser.add_argument('--index',required=True)
args=parser.parse_args();rvc_root=Path(args.rvc_root).resolve();model=Path(args.model).resolve();index=Path(args.index).resolve()
os.chdir(rvc_root);sys.path.insert(0,str(rvc_root));os.environ['weight_root']=str(model.parent)
os.environ['rmvpe_root']=str(rvc_root/'assets/rmvpe');os.environ['OPENBLAS_NUM_THREADS']='1'
saved_argv=sys.argv;sys.argv=[sys.argv[0]]
from configs.config import Config
config=Config();sys.argv=saved_argv
from infer.vc.modules import VC
import soundfile as sf
vc=VC(config);vc.get_vc(model.name);lock=threading.Lock()

class Handler(BaseHTTPRequestHandler):
    def log_message(self,format,*values):pass
    def reply(self,status,payload,content_type='application/json'):
        self.send_response(status);self.send_header('Content-Type',content_type)
        self.send_header('Content-Length',str(len(payload)));self.end_headers();self.wfile.write(payload)
    def do_GET(self):
        if self.path!='/health':return self.reply(404,b'{"error":"not found"}')
        self.reply(200,json.dumps({'status':'ok','voice':'naxida','device':str(config.device)}).encode())
    def do_POST(self):
        if self.path!='/convert':return self.reply(404,b'{"error":"not found"}')
        try:
            size=int(self.headers.get('Content-Length','0'))
            if size<1000 or size>20*1024*1024:raise ValueError('invalid WAV size')
            payload=self.rfile.read(size)
            if not payload.startswith(b'RIFF'):raise ValueError('input is not WAV')
            index_rate=max(0,min(1,float(self.headers.get('X-Index-Rate','0.65'))))
            output_gain=max(.05,min(1,float(self.headers.get('X-Output-Gain','1.0'))))
            with tempfile.TemporaryDirectory(prefix='naxida-rvc-') as directory:
                source=Path(directory)/'input.wav';source.write_bytes(payload)
                with lock:
                    status,result=vc.vc_single(0,str(source),0,'rmvpe',str(index),index_rate,0,1.0,.33)
                if not result or result[0] is None or result[1] is None:raise RuntimeError(status)
                samples=np.asarray(result[1])
                if np.issubdtype(samples.dtype,np.integer):
                    samples=np.rint(samples.astype(np.float32)*output_gain).astype(samples.dtype)
                else:
                    samples=samples*output_gain
                output=io.BytesIO();sf.write(output,samples,result[0],format='WAV',subtype='PCM_16')
            self.reply(200,output.getvalue(),'audio/wav')
        except Exception as exc:
            self.reply(500,json.dumps({'error':str(exc)},ensure_ascii=False).encode())

ThreadingHTTPServer((args.host,args.port),Handler).serve_forever()
