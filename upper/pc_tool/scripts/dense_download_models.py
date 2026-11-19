#!/usr/bin/env python3
"""Download fixed official model releases and verify bytes before activation.

No face images/database are uploaded. --check is offline and never downloads.
The published SFace Git-LFS oid and the downloaded fixed MediaPipe /1 release
are pinned below; an HTTP error, partial download or changed weight is refused.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import time
import urllib.request

MODELS = (
    dict(name='face_landmarker.task',
         url='https://storage.googleapis.com/mediapipe-models/face_landmarker/face_landmarker/float16/1/face_landmarker.task',
         size=3758596, sha256='64184e229b263107bc2b804c6625db1341ff2bb731874b0bcc2fe6544e0bc9ff',
         license='Apache-2.0', role='478-point detector/mesh task bundle'),
    dict(name='face_recognition_sface_2021dec.onnx',
         url='https://media.githubusercontent.com/media/opencv/opencv_zoo/main/models/face_recognition_sface/face_recognition_sface_2021dec.onnx',
         size=38696353, sha256='0ba9fbfa01b5270c96627c4ef784da859931e02f04419c829e83484087c34e79',
         license='Apache-2.0', role='SFace pretrained MobileFaceNet, 128-D embedding'),
)

LICENSES = {
    'MEDIAPIPE_APACHE-2.0.txt': 'https://raw.githubusercontent.com/google-ai-edge/mediapipe/master/LICENSE',
    'SFACE_APACHE-2.0.txt': 'https://raw.githubusercontent.com/opencv/opencv_zoo/main/models/face_recognition_sface/LICENSE',
}

def sha256(path):
    digest=hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda:stream.read(1024*1024),b''):digest.update(chunk)
    return digest.hexdigest()

def valid(path, spec):
    return path.is_file() and path.stat().st_size==spec['size'] and sha256(path)==spec['sha256']

def download(spec, directory):
    target=directory/spec['name']
    if valid(target,spec):
        print('OK',spec['name'],flush=True);return
    partial=target.with_name(target.name+'.part')
    for attempt in range(3):
        offset=partial.stat().st_size if partial.exists() else 0
        if offset>spec['size']:partial.unlink();offset=0
        if offset==spec['size']:
            if valid(partial,spec):partial.replace(target);print('OK',spec['name'],flush=True);return
            partial.unlink();offset=0
        headers={'User-Agent':'DenseFaceModelDownloader/1.0'}
        if offset:headers['Range']='bytes=%d-'%offset
        try:
            request=urllib.request.Request(spec['url'],headers=headers)
            with urllib.request.urlopen(request,timeout=30) as response:
                if offset and response.status==206:
                    content_range=response.headers.get('Content-Range','')
                    if not re.match(r'^bytes %d-'%offset,content_range):
                        raise ValueError('server returned an invalid Content-Range')
                    mode='ab'
                else:mode='wb';offset=0
                with partial.open(mode) as stream:
                    for chunk in iter(lambda:response.read(256*1024),b''):
                        stream.write(chunk);offset+=len(chunk)
                        if offset>spec['size']:raise ValueError('download exceeds expected model size')
            if not valid(partial,spec):
                raise ValueError('model byte count or SHA256 does not match pinned release')
            partial.replace(target)
            print('OK',spec['name'],flush=True);return
        except Exception as exc:
            print('RETRY %d/3 %s: %s'%(attempt+1,spec['name'],exc),flush=True)
            if attempt==2:raise
            time.sleep(1)

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output',type=Path,default=Path(__file__).resolve().parents[1]/'models/denseface')
    parser.add_argument('--check',action='store_true',help='verify existing model files without network requests or writes')
    args=parser.parse_args();folder=args.output.expanduser().resolve()
    if args.check:
        failed=[]
        for spec in MODELS:
            status=valid(folder/spec['name'],spec);print('OK' if status else 'INVALID',spec['name'])
            if not status:failed.append(spec['name'])
        return 1 if failed else 0
    folder.mkdir(parents=True,exist_ok=True)
    for spec in MODELS:download(spec,folder)
    licenses=folder/'licenses';licenses.mkdir(exist_ok=True)
    for name,url in LICENSES.items():
        path=licenses/name
        if path.exists():continue
        with urllib.request.urlopen(url,timeout=20) as response:data=response.read()
        if b'Apache License' not in data:raise ValueError('Unexpected upstream license response: '+name)
        path.write_bytes(data)
    manifest={'schema':1,'model_sources':list(MODELS),
              'hash_basis':'SFace official Git-LFS oid; fixed MediaPipe task release /float16/1, checked 2026-11-12',
              'licenses':LICENSES}
    temp=folder/'MANIFEST.json.tmp';temp.write_text(json.dumps(manifest,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    temp.replace(folder/'MANIFEST.json')
    print('All official model files verified; MANIFEST.json written.',flush=True)
    return 0

if __name__=='__main__':raise SystemExit(main())
