#!/usr/bin/env python3
"""Run real models on a local image; report only aggregate quality/cosine data.

The image and identity features stay on this machine. Transformations of one
photo test pipeline consistency, not real-world identification accuracy.
"""
import argparse,json,sys,time
from pathlib import Path
import cv2
import numpy as np
ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))
from denseface_upgrade.pipeline import Pipeline

def run(pipeline,image):
    variants=[('original',image)]
    h,w=image.shape[:2]
    for angle in (-30,30,60,90,180):
        # Use a large canvas so rotation never cuts off a face at image edges.
        side=int(np.ceil(np.hypot(h,w)));canvas=np.full((side,side,3),127,np.uint8)
        y=(side-h)//2;x=(side-w)//2;canvas[y:y+h,x:x+w]=image
        matrix=cv2.getRotationMatrix2D((side/2,side/2),angle,1.)
        variants.append(('roll_%d'%angle,cv2.warpAffine(canvas,matrix,(side,side),borderValue=(127,127,127))))
    variants.append(('dimmer',np.clip(image.astype(float)*.8,0,255).astype(np.uint8)))
    results=[];reference=None
    for name,frame in variants:
        started=time.monotonic();samples=[]
        # Rotated detection retries cycle over orientations. Retry on this static
        # diagnostic only; normal runtime uses distinct camera exposures.
        for attempt in range(3):
            samples=pipeline.extract(frame)
            if any(s.quality.ok for s in samples):break
        report=dict(case=name,faces=len(samples),elapsed_ms=round((time.monotonic()-started)*1000,2))
        if len(samples)==1:
            face=samples[0];report.update(landmarks=len(face.landmarks),quality_ok=bool(face.quality.ok),
                reasons=face.quality.get('reasons',[]),pose=face.quality.get('pose'))
            if face.vector is not None:
                if reference is None and name=='original':reference=face.vector
                report['cosine_to_original']=float(np.dot(reference,face.vector)) if reference is not None else None
        results.append(report)
    return dict(descriptor=pipeline.descriptor,cases=results,
                limitation='same-photo perturbations; not an independent identity recall/FAR benchmark')

def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--image',type=Path,required=True)
    p.add_argument('--root',type=Path,default=ROOT);p.add_argument('--output',type=Path)
    a=p.parse_args();image=cv2.imdecode(np.fromfile(str(a.image),np.uint8),cv2.IMREAD_COLOR)
    if image is None:raise ValueError('image unavailable')
    pipeline=Pipeline(a.root)
    try:report=run(pipeline,image)
    finally:pipeline.close()
    text=json.dumps(report,ensure_ascii=False,indent=2)
    if a.output:a.output.parent.mkdir(parents=True,exist_ok=True);a.output.write_text(text,encoding='utf-8')
    print(text)
    return 0 if report['cases'][0].get('quality_ok') else 2
if __name__=='__main__':raise SystemExit(main())
