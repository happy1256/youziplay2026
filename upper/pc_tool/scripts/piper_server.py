#!/usr/bin/env python3
"""Loopback-only Piper service that keeps the female voices loaded."""
from __future__ import annotations
import argparse,io,json,threading,wave
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from piper import PiperVoice,SynthesisConfig

parser=argparse.ArgumentParser()
parser.add_argument('--host',default='127.0.0.1');parser.add_argument('--port',type=int,default=8179)
parser.add_argument('--zh',required=True);parser.add_argument('--en',required=True)
args=parser.parse_args()
voices={'zh':PiperVoice.load(args.zh),'en':PiperVoice.load(args.en)}
lock=threading.Lock()

class Handler(BaseHTTPRequestHandler):
    def log_message(self,format,*values):pass
    def reply(self,status,payload,content_type='application/json'):
        self.send_response(status);self.send_header('Content-Type',content_type)
        self.send_header('Content-Length',str(len(payload)));self.end_headers();self.wfile.write(payload)
    def do_GET(self):
        if self.path!='/health':return self.reply(404,b'{"error":"not found"}')
        self.reply(200,json.dumps({'status':'ok','voices':['zh-huayan','en-amy']}).encode())
    def do_POST(self):
        if self.path!='/synthesize':return self.reply(404,b'{"error":"not found"}')
        try:
            size=int(self.headers.get('Content-Length','0'))
            if size<=0 or size>65536:raise ValueError('invalid request size')
            data=json.loads(self.rfile.read(size));text=str(data.get('text','')).strip()
            if not text:raise ValueError('text is empty')
            language='zh' if data.get('language')=='zh' else 'en'
            config=SynthesisConfig(length_scale=max(.75,min(2.5,float(data.get('length_scale',1.25)))),
                                   volume=max(.05,min(1.0,float(data.get('volume',.6)))))
            output=io.BytesIO()
            with lock,wave.open(output,'wb') as stream:
                voices[language].synthesize_wav(text,stream,syn_config=config)
            self.reply(200,output.getvalue(),'audio/wav')
        except Exception as exc:
            self.reply(400,json.dumps({'error':str(exc)},ensure_ascii=False).encode())

ThreadingHTTPServer((args.host,args.port),Handler).serve_forever()
