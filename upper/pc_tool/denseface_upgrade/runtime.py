"""Adapter preserving VisionService/FaceEntry and the existing event callback."""
from datetime import datetime
import hashlib
import json
import logging
from pathlib import Path
import time

import numpy as np

from .matching import TemporalMatcher, normalize_vector
from .pipeline import Pipeline
from .storage import DenseStore

LOG=logging.getLogger('guard.denseface.runtime')

class DenseRuntime:
    def __init__(self,root,config):
        self.root=Path(root);self.config=config;self.pipeline=Pipeline(root,config)
        self.descriptor=self.pipeline.descriptor;self.matcher=TemporalMatcher(config.get('matching',{}))
        self.profiles=[];self._gallery_at=-1.;self.current_frame_id=None;self.last_frame_id=None
        self._seen={};self.db_path=None;self._notice_at=0.

    def _database(self,owner_source):
        facade=getattr(owner_source,'__self__',None)
        store=getattr(facade,'store',None)
        if store is not None:return Path(store.path)
        # Standalone adapters can explicitly provide the exact DB file.
        name=self.config.get('database')
        if name:return self.root/name
        from core.config import Config
        return Config.load(self.root/'core/config.json',base_dir=self.root).output_dir()/'opi_host.db'

    def gallery(self,owner_source,now):
        if now-self._gallery_at<float(self.config.get('gallery_refresh_seconds',1.)):return self.profiles
        self._gallery_at=now
        try:
            self.db_path=self._database(owner_source)
            self.profiles=DenseStore(self.db_path).profiles(self.descriptor)
        except Exception:
            LOG.exception('dense gallery read failed');self.profiles=[]
        return self.profiles

    def detect(self,frame):return self.pipeline.prepare(frame)

    def attach(self,service,entries,detections,now,frame_id=None):
        profiles=self.gallery(service._owner_source,now);queries=[]
        for sample in detections:
            vector=None
            if sample.quality.ok:
                try:vector=self.pipeline.encode(sample)
                except Exception:LOG.exception('recognition feature extraction failed')
            queries.append(dict(box=sample.box,vector=vector,quality_ok=sample.quality.ok,
                                geometry_id=getattr(sample,'geometry_id',None)))
        results=self.matcher.update(queries,profiles,self.current_frame_id if frame_id is None else frame_id,now,self.descriptor)
        for entry,sample,result in zip(entries,detections,results):
            entry.vector=sample.vector;entry.dense_state=result['state'];entry.track_id=result['track_id']
            entry.score=float(result['score']) if result['score'] is not None else 0.
            entry.margin=float(result['margin']) if result['margin'] is not None else 0.
            entry.recognized=result['state'] in ('owner','unknown');entry.is_owner=result['state']=='owner'
            entry.owner_id=result['owner_id'];entry.name=result['name']
            entry.status_text={'pending':'待确认','uncertain':'疑似，待确认',
                               'database_pending':'人脸库待迁移'}.get(result['state'],'检测中')
            if not sample.quality.ok:
                hints={'blurred':'请保持镜头稳定','bad_lighting':'请调整光线','clipped_lighting':'避免强光或过暗',
                       'low_contrast':'请增加均匀照明','face_too_small':'请靠近镜头',
                       'pose_too_large':'请稍微正对镜头','pose_inconsistent':'请调整角度','pose_failed':'请调整角度',
                       'invalid_face_geometry':'请减少遮挡'}
                entry.status_text='质量不足：'+hints.get(sample.quality.get('reasons',[''])[0] if sample.quality.get('reasons') else '', '请调整位置')
        service.last_embed_ms=self.pipeline.last_ms
        if not profiles and now-self._notice_at>30:
            service._notify('没有与当前模型一致的稠密人脸特征，请先运行dense_migrate.py；当前不会把住户直接标成陌生人')
            self._notice_at=now

    def record_events(self,service,frame,entries,now):
        if service._event_sink is None:return
        for entry in entries:
            if not entry.recognized:continue
            key=('owner',entry.owner_id) if entry.is_owner else ('unknown',entry.track_id)
            gap=30. if entry.is_owner else max(5.,float(service.cfg.dedupe_seconds))
            if now-self._seen.get(key,-1e9)<gap:continue
            self._seen[key]=now
            if len(self._seen)>256:self._seen={key:now}
            try:
                # Old stranger clustering expects a 512-D legacy descriptor.
                # Do not send 128-D vectors into that incompatible interface.
                service._event_sink(dict(kind='owner' if entry.is_owner else 'unrecognized',
                    owner_id=entry.owner_id or None,name=entry.name or '陌生人',
                    score=max(0.,min(1.,entry.score)),frame=frame,vector=None,
                    descriptor=self.descriptor,stranger_id=None,new=False,box=entry.box))
            except Exception:LOG.exception('recognition event persistence failed')

    def enroll(self,store,owner_id,name,frames,gender='',phone='',cancelled=None,prepared_samples=None):
        def check_cancelled():
            if cancelled is not None and cancelled():
                raise InterruptedError('采集已取消，未保存本次住户登记记录')
        check_cancelled()
        if not 3<=len(frames)<=5:raise ValueError('登记需要3至5张独立、清晰的单人人脸图像')
        if prepared_samples is not None and len(prepared_samples)!=len(frames):
            raise ValueError('登记画面与共享人脸结果数量不一致')
        samples=[];digests=set()
        for index,frame in enumerate(frames):
            check_cancelled()
            digest=hashlib.sha256(np.ascontiguousarray(frame).tobytes()).hexdigest()
            if digest in digests:raise ValueError('重复登记图像，请重新采集独立相机帧')
            digests.add(digest)
            if prepared_samples is None:
                found=self.pipeline.extract(frame)
                if len(found)!=1:raise ValueError('登记必须只有一张脸，请让其他人离开画面')
                sample=found[0]
            else:
                # A matching immutable source object and model descriptor bind
                # the cached result to this exact image, never a nearby frame.
                sample=prepared_samples[index]
                if (getattr(sample,'source_frame',None) is not frame
                        or getattr(sample,'pipeline_descriptor',None)!=self.descriptor):
                    raise ValueError('登记画面与共享人脸结果来源不一致')
            if not sample.quality.ok:raise ValueError('登记画面质量不足：'+sample.quality.reason)
            if prepared_samples is not None:self.pipeline.encode(sample)
            samples.append(sample)
        vectors=[s.vector for s in samples]
        # Reject mixed people; a mean of unrelated faces cannot be an identity.
        matrix=np.stack(vectors)@np.stack(vectors).T
        minimum=float(self.config.get('enrollment_consistency',.35))
        if np.min(matrix[np.triu_indices(len(samples),1)])<minimum:
            raise ValueError('采集帧不像同一人，请保持同一个人在画面内重新登记')
        vector=normalize_vector(np.mean(vectors,axis=0))
        check_cancelled()
        dense=DenseStore(store.path);dense.migrate()
        # Preserve the old fixed-size export field using its actual legacy
        # algorithm, clearly versioned. New recognition uses only dense_embedding.
        from opi_host.vision_embedding import embedding,descriptor_for
        legacy=normalize_legacy(embedding('fallback',None,samples[len(samples)//2].face))
        check_cancelled()
        dense.backup();photos=[]
        for index,frame in enumerate(frames):
            check_cancelled()
            photos.append(store.archive(frame,prefix='dense_enroll_%s_%d'%(owner_id,index),source='enroll'))
        photo=photos[len(photos)//2];now=datetime.now().isoformat(timespec='seconds')
        payload=np.asarray(legacy,dtype='<f4').tobytes()
        with store.connect() as db:
            check_cancelled()
            db.execute('BEGIN IMMEDIATE')
            # Once the atomic identity transaction starts, finish it and report
            # success; a late UI cancel must not misreport a committed record.
            db.execute('''INSERT INTO owners(owner_id,name,gender,phone,photo_path,embedding,embedding_sha256,created_at,updated_at,descriptor)
                VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(owner_id) DO UPDATE SET name=excluded.name,gender=excluded.gender,
                phone=excluded.phone,photo_path=excluded.photo_path,embedding=excluded.embedding,
                embedding_sha256=excluded.embedding_sha256,updated_at=excluded.updated_at,descriptor=excluded.descriptor''',
                (owner_id,name,gender,phone,photo,payload,hashlib.sha256(payload).hexdigest(),now,now,descriptor_for('fallback')))
            dense.save_dense(owner_id,vector,self.descriptor,samples[len(samples)//2].landmarks,len(samples),db=db,
                             templates=[s.vector for s in samples])
        self._gallery_at=-1.;self.matcher.reset()
        try:
            store.add_event('system',owner_id=owner_id,name='稠密人脸登记 '+name,score=1.,snap_path=photo)
        except Exception:
            # Identity is already committed. Ancillary event logging must not
            # make the UI claim that a successfully saved resident was lost.
            LOG.exception('住户登记已保存，但登记事件日志写入失败')
        return dict(vector=vector,photo_path=photo,descriptor=self.descriptor,samples=len(samples))

def normalize_legacy(vector):
    result=np.asarray(vector,dtype=np.float32).reshape(-1)
    if result.size!=512 or not np.isfinite(result).all() or np.linalg.norm(result)<1e-9:
        raise ValueError('兼容特征字段无效，未写入任何住户数据')
    return result/np.linalg.norm(result)
