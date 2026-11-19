#!/usr/bin/env python3
"""Evaluate held-out identities/photographs; do not tune using enrollment copies.

CSV columns: identity,path,split. split is gallery or test. Unknown people must
have identities absent from gallery. Images and features remain local.
"""
import argparse,csv,hashlib,json,sys
from pathlib import Path
import cv2
import numpy as np
ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))
from denseface_upgrade.pipeline import Pipeline
from denseface_upgrade.matching import normalize_vector

def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--csv',type=Path,required=True)
    p.add_argument('--root',type=Path,default=ROOT);p.add_argument('--output',type=Path,default=Path('dense-evaluation.json'))
    a=p.parse_args();gallery={};queries=[];seen={};rejected=0;pipeline=Pipeline(a.root)
    try:
        with a.csv.open(encoding='utf-8-sig',newline='') as stream:
            for row in csv.DictReader(stream):
                identity=row['identity'].strip();split=row['split'].strip()
                if not identity or split not in ('gallery','test'):raise ValueError('invalid CSV identity/split')
                path=a.csv.parent/row['path'];image=cv2.imdecode(np.fromfile(str(path),np.uint8),cv2.IMREAD_COLOR)
                if image is None:rejected+=1;continue
                digest=hashlib.sha256(image.tobytes()).hexdigest()
                if digest in seen:raise ValueError('同一照片重复或跨gallery/test复用，不能评估真实泛化')
                seen[digest]=split
                faces=pipeline.extract(image)
                if len(faces)!=1 or not faces[0].quality.ok:rejected+=1;continue
                vector=faces[0].vector
                if split=='gallery':gallery.setdefault(identity,[]).append(vector)
                else:queries.append((identity,vector))
    finally:pipeline.close()
    if not gallery or not queries:raise ValueError('需要独立的登记和测试照片')
    ids=sorted(gallery);matrix=np.stack([normalize_vector(np.mean(gallery[i],axis=0)) for i in ids])
    known=[];unknown=[]
    for identity,vector in queries:
        scores=matrix@vector;order=np.argsort(-scores);best=int(order[0])
        margin=float(scores[best]-scores[order[1]]) if len(ids)>1 else float(scores[best]+1)
        result=(float(scores[best]),margin,ids[best]==identity)
        (known if identity in gallery else unknown).append(result)
    table=[]
    for threshold in (.363,.40,.45,.50,.55,.60,.65):
        rejects=sum(not (score>=threshold and margin>=.06 and correct) for score,margin,correct in known)
        false_accepts=sum(score>=threshold and margin>=.06 for score,margin,_ in unknown)
        table.append(dict(threshold=threshold,known_miss_rate=rejects/len(known) if known else None,
                          unknown_false_accept_rate=false_accepts/len(unknown) if unknown else None))
    report=dict(gallery_identities=len(ids),known_test_images=len(known),unknown_test_images=len(unknown),
                quality_rejected_images=rejected,thresholds=table,
                note='Image-level held-out evaluation, not a certified security FAR/FRR. '
                     'Use different sessions and at least hundreds of independent known/unknown samples; '
                     'temporal confirmation needs separate real video validation.')
    a.output.write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8');print(json.dumps(report,ensure_ascii=False,indent=2))

if __name__=='__main__':main()
