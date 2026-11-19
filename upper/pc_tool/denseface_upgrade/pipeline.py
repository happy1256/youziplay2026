"""One preprocessing/embedding path for registration, migration and recognition.

MediaPipe predicts 478 genuine mesh landmarks. Pose/quality use the mesh;
stable eye contours, nose and mouth anchors align to SFace's training template.
The mesh is not an identity feature. SFace supplies a learned 128-D embedding.
"""
from dataclasses import dataclass, field
import hashlib
import json
import logging
from pathlib import Path
import threading
import time

import cv2
import numpy as np

from .geometry import align_face, landmarks_to_pixels, quality_report
from .matching import normalize_vector

LOG = logging.getLogger('guard.denseface.pipeline')

class Quality(dict):
    def __getattr__(self, name):
        if name=='reason': return ', '.join(self.get('reasons', []))
        try:return self[name]
        except KeyError:raise AttributeError(name)
    def __float__(self):return float(self.get('score',0.))

@dataclass
class FaceSample:
    box: tuple
    landmarks: np.ndarray
    quality: Quality
    face: object = None
    vector: object = None
    rotation_deg: int = 0
    source: str = 'mediapipe478'
    source_frame: object = field(default=None,repr=False,compare=False)
    pipeline_descriptor: str = ''

def load_config(root):
    path=Path(root)/'denseface.json'
    return json.loads(path.read_text(encoding='utf-8')) if path.exists() else {'enabled':False}

def _sha(path):
    digest=hashlib.sha256()
    with Path(path).open('rb') as stream:
        for chunk in iter(lambda:stream.read(1024*1024), b''):digest.update(chunk)
    return digest.hexdigest()

class Pipeline:
    def __init__(self, root, config=None):
        self.root=Path(root);self.config=config if config is not None else load_config(root)
        # MediaPipe and SFace are different native objects. Separate locks let
        # fresh geometry proceed while the lower-priority identity worker
        # encodes the previous exposure; neither object is called concurrently
        # with itself.
        self.landmark_lock=threading.RLock();self.embed_lock=threading.RLock()
        self.lock=self.landmark_lock  # compatibility for older integrations
        self.last_ms=0.;self._rotation=0
        self._detect_seq=0;self._long_range_hold=0
        self.last_detection_width=0;self.long_range_active=False
        self._roi_box=None;self._roi_scan_index=0
        self.roi_active=False;self.last_detection_region=None
        folder=self.root/self.config.get('model_dir','models/denseface')
        task=folder/'face_landmarker.task';model=folder/'face_recognition_sface_2021dec.onnx'
        if not task.is_file() or not model.is_file():
            raise FileNotFoundError('缺少稠密人脸模型，请运行 scripts/dense_download_models.py')
        hashes={'mesh':_sha(task),'sface':_sha(model)}
        if hashes['mesh']!='64184e229b263107bc2b804c6625db1341ff2bb731874b0bcc2fe6544e0bc9ff':
            raise ValueError('FaceLandmarker模型校验失败')
        if hashes['sface']!='0ba9fbfa01b5270c96627c4ef784da859931e02f04419c829e83484087c34e79':
            raise ValueError('SFace模型校验失败，拒绝混用模型')
        # Both weights are fingerprinted into the database descriptor even if
        # this is a manually provisioned package without a download manifest.
        self.descriptor='mp478-sface128-align112-v1:'+hashlib.sha256(
            json.dumps(hashes,sort_keys=True).encode()).hexdigest()[:24]
        import mediapipe as mp
        self.mp=mp
        options=mp.tasks.vision.FaceLandmarkerOptions(
            base_options=mp.tasks.BaseOptions(model_asset_path=str(task.resolve())),
            running_mode=mp.tasks.vision.RunningMode.IMAGE,
            num_faces=int(self.config.get('max_faces',3)),
            min_face_detection_confidence=float(self.config.get('detection_confidence',.5)),
            min_face_presence_confidence=float(self.config.get('presence_confidence',.5)),
            min_tracking_confidence=.5,output_face_blendshapes=False,
            output_facial_transformation_matrixes=False)
        self.landmarker=mp.tasks.vision.FaceLandmarker.create_from_options(options)
        self.recognizer=cv2.FaceRecognizerSF_create(str(model.resolve()),'',
            cv2.dnn.DNN_BACKEND_OPENCV,cv2.dnn.DNN_TARGET_CPU)
        cv2.setNumThreads(int(self.config.get('opencv_threads',2)))
        LOG.info('dense backend ready: %s; actual backend=CPU; no Ascend claim',self.descriptor)

    def _landmarks(self, frame, detection_width=None):
        height,width=frame.shape[:2]
        target=float(detection_width or self.config.get('detection_width',640))
        max_upscale=max(1.,min(2.,float(self.config.get('max_detection_upscale',1.5))))
        scale=min(max_upscale,target/max(height,width))
        small=(cv2.resize(frame,None,fx=scale,fy=scale,interpolation=
                cv2.INTER_CUBIC if scale>1 else cv2.INTER_AREA)
               if abs(scale-1.)>.01 else frame)
        self.last_detection_width=int(round(max(height,width)*scale))
        rgb=cv2.cvtColor(small,cv2.COLOR_BGR2RGB)
        image=self.mp.Image(image_format=self.mp.ImageFormat.SRGB,data=np.ascontiguousarray(rgb))
        result=self.landmarker.detect(image)
        return [landmarks_to_pixels(points,frame.shape) for points in result.face_landmarks]

    @staticmethod
    def _smallest_face_span(found):
        spans=[]
        for points in found:
            xy=np.asarray(points)[:468,:2]
            if xy.size:
                spans.append(float(min(np.ptp(xy[:,0]),np.ptp(xy[:,1]))))
        return min(spans) if spans else float('inf')

    def _adaptive_landmarks(self,frame):
        """Fast normal scan plus a bounded high-resolution retry for distant faces."""
        self._detect_seq+=1
        base=max(160,int(self.config.get('detection_width',640)))
        long_width=max(base,int(self.config.get('long_range_detection_width',base)))
        interval=max(1,int(self.config.get('long_range_interval',2)))
        hold_frames=max(1,int(self.config.get('long_range_hold_frames',12)))
        small_limit=max(16,float(self.config.get('long_range_face_pixels',160)))
        self.roi_active=False
        self.last_detection_region=(0,0,frame.shape[1],frame.shape[0])
        roi_enabled=bool(self.config.get('roi_tracking',False))
        if roi_enabled and self.config.get('roi_global_each_frame',False):
            # Every exposure sees the whole scene. A crop refines the original
            # distant target, rather than hiding other entrants for 3 frames.
            found=self._landmarks(frame,base)
            region=getattr(self,'_roi_box',None)
            if region is not None or not found:
                region=region if region is not None else self._next_search_region(frame.shape)
                refined=self._region_landmarks(frame,region)
                found=self._merge_regions(found,refined)
            self.long_range_active=self.roi_active
            self._remember_roi(found,frame.shape,small_limit)
            return found
        refresh=max(2,int(self.config.get('roi_full_interval',4)))
        region=getattr(self,'_roi_box',None)
        tried_roi=False
        if roi_enabled and region is not None and self._detect_seq%refresh:
            tried_roi=True
            found=self._region_landmarks(frame,region)
            if found:
                self._remember_roi(found,frame.shape,small_limit)
                self.long_range_active=True
                return found
            self._roi_box=None
        use_long=self._long_range_hold>0 and long_width>base
        width=long_width if use_long else base
        found=self._landmarks(frame,width)
        used_long=use_long
        # Crop search, unlike whole-image resizing, gives a small face a larger
        # fraction of MediaPipe's fixed detector input. One retry at most/frame.
        roi_search=roi_enabled and bool(self.config.get('roi_reacquire',False))
        if not found and roi_search and not tried_roi:
            region=region if region is not None else self._next_search_region(frame.shape)
            found=self._region_landmarks(frame,region)
            used_long=True
        elif not found and not roi_search and not use_long and long_width>base and self._detect_seq%interval==0:
            found=self._landmarks(frame,long_width);used_long=True
        small=bool(found) and self._smallest_face_span(found)<=small_limit
        if small:
            self._long_range_hold=hold_frames
        elif self._long_range_hold>0:
            self._long_range_hold-=1
        self.long_range_active=bool(used_long)
        if roi_enabled:self._remember_roi(found,frame.shape,small_limit)
        return found

    def _region_landmarks(self,frame,region):
        """Restore crop landmarks to original exposure coordinates before PID."""
        x,y,w,h=map(int,region)
        crop=frame[y:y+h,x:x+w]
        if crop.size==0:return []
        width=max(160,min(960,int(self.config.get('roi_detection_width',512))))
        found=self._landmarks(crop,width)
        restored=[]
        for points in found:
            points=np.asarray(points).copy()
            points[:,0]+=x;points[:,1]+=y
            restored.append(points)
        self.roi_active=True;self.last_detection_region=(x,y,w,h)
        return restored

    def _next_search_region(self,shape):
        h,w=shape[:2]
        # Center first, then overlapping sides/corners. Never queue old frames.
        positions=((.25,.25),(0.,.25),(.5,.25),(.25,0.),(.25,.5),
                   (0.,0.),(.5,0.),(0.,.5),(.5,.5))
        index=getattr(self,'_roi_scan_index',0)
        fx,fy=positions[index%len(positions)];self._roi_scan_index=index+1
        rw=max(32,w//2);rh=max(32,h//2)
        return (min(w-rw,int(w*fx)),min(h-rh,int(h*fy)),rw,rh)

    def _remember_roi(self,found,shape,small_limit):
        if not found:
            if time.monotonic()-getattr(self,'_preferred_seen_at',0.)>1.:
                self._roi_box=None
            return
        h,w=shape[:2]
        # The largest face remains the initial target, as in the tracking service.
        selected=max(found,key=lambda p:float(np.prod(np.ptp(np.asarray(p)[:468,:2],axis=0))))
        preferred=getattr(self,'_preferred_box',None)
        if preferred is not None and time.monotonic()-getattr(self,'_preferred_seen_at',0.)<=1.:
            px,py,pw,ph=preferred
            candidates=[]
            for points in found:
                xy=np.asarray(points)[:468,:2];low=xy.min(axis=0);high=xy.max(axis=0)
                center=(low+high)/2
                distance=float(np.linalg.norm(center-np.array((px+pw/2,py+ph/2))))
                if distance<max(pw,ph)*.8:candidates.append((distance,points))
            if not candidates:return  # Retain old target ROI briefly, don't jump to a newcomer.
            selected=min(candidates,key=lambda item:item[0])[1]
        xy=np.asarray(selected)[:468,:2]
        low=xy.min(axis=0);high=xy.max(axis=0);span=high-low
        if min(span)>small_limit:
            self._roi_box=None
            return
        padding=max(2.,min(6.,float(self.config.get('roi_padding',4.))))
        rw=min(w,max(int(w*.30),int(span[0]*padding)))
        rh=min(h,max(int(h*.30),int(span[1]*padding)))
        center=(low+high)*.5
        x=max(0,min(w-rw,int(center[0]-rw/2)))
        y=max(0,min(h-rh,int(center[1]-rh/2)))
        self._roi_box=(x,y,rw,rh)

    def set_primary_box(self,box,source_at):
        with self.landmark_lock:
            if box is not None:
                self._preferred_box=tuple(box);self._preferred_seen_at=source_at

    @staticmethod
    def _merge_regions(global_points,refined_points):
        from .matching import box_iou
        def box(points):
            xy=np.asarray(points)[:468,:2];low=xy.min(axis=0);high=xy.max(axis=0)
            return (*low,*(high-low))
        # The original-pixel crop result replaces its coarse duplicate; each
        # returned geometry still belongs to this same real exposure.
        result=list(global_points)
        for points in refined_points:
            current=box(points)
            result=[old for old in result if box_iou(current,box(old))<.3]
            result.append(points)
        refined_ids={id(points) for points in refined_points}
        return [points for points in result if id(points) in refined_ids]+[points for points in result if id(points) not in refined_ids]

    @staticmethod
    def _restore(points,k,shape):
        h,w=shape[:2];out=points.copy();x=points[:,0];y=points[:,1]
        if k==1:out[:,0]=w-1-y;out[:,1]=x
        elif k==2:out[:,0]=w-1-x;out[:,1]=h-1-y
        elif k==3:out[:,0]=y;out[:,1]=h-1-x
        return out

    def prepare(self, frame):
        if frame is None or not isinstance(frame,np.ndarray) or frame.ndim!=3 or frame.shape[2]!=3 or frame.size==0:
            raise ValueError('需要有效的OpenCV BGR图像')
        started=time.monotonic()
        with self.landmark_lock:
            try:
                found=self._adaptive_landmarks(frame);rotation=0
                # One bounded retry per exposure, not three expensive scans on
                # every frame. Subsequent exposures cycle through orientations.
                if not found and self.config.get('rotation_retry',True):
                    self._rotation=self._rotation%3+1;rotation=self._rotation
                    rotated=np.ascontiguousarray(np.rot90(frame,rotation))
                    found=[self._restore(p,rotation,frame.shape) for p in self._landmarks(rotated)]
            except Exception:
                LOG.exception('landmark detection failed');raise
        samples=self._prepare_samples(frame,found,rotation)
        if samples and not any(s.quality.ok for s in samples) and rotation==0 and self.config.get('rotation_retry',True):
            with self.landmark_lock:
                self._rotation=self._rotation%3+1;k=self._rotation
                rotated=np.ascontiguousarray(np.rot90(frame,k))
                retry=[self._restore(p,k,frame.shape) for p in self._landmarks(rotated)]
            alternative=self._prepare_samples(frame,retry,k)
            if any(s.quality.ok for s in alternative):samples=alternative
        self.last_ms=(time.monotonic()-started)*1000
        return samples

    def _prepare_samples(self,frame,found,rotation):
        samples=[];h,w=frame.shape[:2]
        for points in found:
            try:
                if len(points)<468:raise ValueError('landmarker returned fewer than 468 real points')
                low=np.floor(points[:468,:2].min(axis=0));high=np.ceil(points[:468,:2].max(axis=0))
                x0,y0=max(0,int(low[0])),max(0,int(low[1]));x1,y1=min(w,int(high[0])),min(h,int(high[1]))
                box=(x0,y0,max(0,x1-x0),max(0,y1-y0))
                if min(box[2:])<=0:continue
                report=Quality(quality_report(frame,points,box,self.config.get('quality',{})))
                aligned=align_face(frame,points) if report.ok else None
                if not report.ok:LOG.debug('quality rejected: %s',report.reason)
                samples.append(FaceSample(box,points,report,aligned,rotation_deg=rotation*90,
                    source_frame=frame,pipeline_descriptor=getattr(self,'descriptor','')))
            except Exception:LOG.exception('landmark alignment/quality failed')
        return samples

    def encode(self, sample):
        if not sample.quality.ok or sample.face is None:
            raise ValueError('人脸质量不足：'+sample.quality.reason)
        try:
            with self.embed_lock:
                if (sample.vector is not None and getattr(sample,'pipeline_descriptor','')
                        and sample.pipeline_descriptor==self.descriptor):
                    return normalize_vector(sample.vector)
                vector=self.recognizer.feature(np.ascontiguousarray(sample.face))
                sample.vector=normalize_vector(vector)
                return sample.vector
        except Exception:LOG.exception('deep embedding failed');raise

    def extract(self, frame):
        samples=self.prepare(frame)
        for sample in samples:
            if sample.quality.ok:self.encode(sample)
        return samples

    def close(self):
        with self.landmark_lock:self.landmarker.close()
