"""Dense-landmark geometry, similarity alignment and conservative quality gates.

SFace's 112px template is the exact template in OpenCV's
modules/objdetect/src/face_recognize.cpp. A 2D similarity transform corrects
translation, scale and in-plane roll. It cannot recover occluded facial detail
or undo large out-of-plane yaw/pitch. Generic solvePnP angles are approximate,
not calibrated head-pose measurements.
"""
from dataclasses import dataclass
import math

import cv2
import numpy as np

SFACE_TEMPLATE=np.array([[38.2946,51.6963],[73.5318,51.5014],[56.0252,71.7366],
                         [41.5493,92.3655],[70.7299,92.2041]],dtype=np.float64)
POSE_INDICES=(1,152,33,263,61,291)
# Face-relative millimetres in an image-y-down, camera-z-forward convention.
POSE_MODEL=np.array([[0,0,0],[0,330,65],[-225,-170,135],[225,-170,135],
                     [-150,150,125],[150,150,125]],dtype=np.float64)


def landmarks_to_pixels(landmarks,image_shape,normalized=True):
    """Convert 468/478 real MediaPipe landmarks; no synthetic point expansion."""
    if isinstance(landmarks,np.ndarray):points=np.asarray(landmarks,dtype=np.float64)
    else:
        points=np.asarray([[p.x,p.y,getattr(p,'z',0.)] if hasattr(p,'x') else p for p in landmarks],dtype=np.float64)
    if points.ndim!=2 or points.shape[0]<468 or points.shape[1] not in (2,3) or not np.isfinite(points).all():
        raise ValueError('expected at least 468 finite 2D/3D face landmarks')
    points=points.copy()
    if points.shape[1]==2:points=np.column_stack((points,np.zeros(len(points))))
    if normalized:
        h,w=image_shape[:2];points[:,0]*=w;points[:,1]*=h;points[:,2]*=w
    return points


def five_points(points):
    points=np.asarray(points,dtype=np.float64)
    if points.ndim!=2 or len(points)<468 or points.shape[1]<2 or not np.isfinite(points).all():
        raise ValueError('invalid dense face landmarks')
    # Keep anatomical topology rather than sorting x coordinates: sorting would
    # swap eye identities in a heavily rolled or upside-down exposure.
    return np.array([points[[33,133,159,145],:2].mean(axis=0),
                     points[[362,263,386,374],:2].mean(axis=0),points[1,:2],
                     points[61,:2],points[291,:2]],dtype=np.float64)


def similarity_matrix(source,destination=SFACE_TEMPLATE):
    source=np.asarray(source,dtype=np.float64);destination=np.asarray(destination,dtype=np.float64)
    if source.ndim!=2 or source.shape!=destination.shape or source.shape[1]!=2 or len(source)<3:
        raise ValueError('need matching Nx2 landmark sets with N>=3')
    if not np.isfinite(source).all() or not np.isfinite(destination).all():raise ValueError('non-finite landmark')
    src=source-source.mean(axis=0);dst=destination-destination.mean(axis=0)
    variance=float(np.sum(src*src)/len(src))
    if variance<1e-12 or np.linalg.matrix_rank(src)<2:raise ValueError('degenerate landmark geometry')
    covariance=dst.T@src/len(src)
    u,s,vt=np.linalg.svd(covariance)
    signs=np.ones(2);signs[-1]=1. if np.linalg.det(u@vt)>=0 else -1.
    rotation=u@np.diag(signs)@vt
    scale=float(s@signs)/variance
    if not math.isfinite(scale) or scale<=0:raise ValueError('invalid alignment scale')
    offset=destination.mean(axis=0)-scale*rotation@source.mean(axis=0)
    return np.column_stack((scale*rotation,offset)).astype(np.float32)


def align_face(image,points):
    if image is None or image.size==0:raise ValueError('empty image')
    matrix=similarity_matrix(five_points(points))
    return cv2.warpAffine(image,matrix,(112,112),flags=cv2.INTER_LINEAR,borderMode=cv2.BORDER_CONSTANT)


def estimate_pose(points,image_shape):
    points=np.asarray(points,dtype=np.float64)
    if points.ndim!=2 or len(points)<468 or points.shape[1]<2 or not np.isfinite(points).all():
        raise ValueError('invalid pose landmarks')
    h,w=image_shape[:2];f=float(max(w,h))
    camera=np.array([[f,0,w/2.],[0,f,h/2.],[0,0,1.]],dtype=np.float64)
    observed=np.ascontiguousarray(points[list(POSE_INDICES),:2])
    success,rvec,tvec=cv2.solvePnP(POSE_MODEL,observed,camera,np.zeros(4),flags=cv2.SOLVEPNP_EPNP)
    if not success:raise ValueError('pose initialization failed')
    success,rvec,tvec=cv2.solvePnP(POSE_MODEL,observed,camera,np.zeros(4),rvec,tvec,True,flags=cv2.SOLVEPNP_ITERATIVE)
    if not success:raise ValueError('pose refinement failed')
    rotation,_=cv2.Rodrigues(rvec)
    depths=(rotation@POSE_MODEL.T+tvec).T[:,2]
    if (depths<=0).any():raise ValueError('pose solution lies behind camera')
    angles=cv2.RQDecomp3x3(rotation)[0]
    projected,_=cv2.projectPoints(POSE_MODEL,rvec,tvec,camera,np.zeros(4))
    eye_span=float(np.linalg.norm(observed[2]-observed[3]))
    if eye_span<4:raise ValueError('eye span too small for pose')
    error=float(np.linalg.norm(projected.reshape(-1,2)-observed,axis=1).mean()/eye_span)
    return dict(pitch=float(angles[0]),yaw=float(angles[1]),roll=float(angles[2]),reprojection_error=error)


@dataclass(frozen=True)
class QualityConfig:
    min_face_pixels: int=60
    min_brightness: float=35.
    max_brightness: float=225.
    min_blur: float=45.
    min_contrast: float=10.
    max_dark_fraction: float=.60
    max_bright_fraction: float=.50
    max_abs_yaw: float=40.
    max_abs_pitch: float=35.
    max_abs_roll: float=180.
    max_reprojection_error: float=.15

    def __post_init__(self):
        if not all(math.isfinite(float(value)) for value in (
                self.min_face_pixels,self.min_brightness,self.max_brightness,self.min_blur,
                self.min_contrast,self.max_dark_fraction,self.max_bright_fraction,
                self.max_abs_yaw,self.max_abs_pitch,self.max_abs_roll,self.max_reprojection_error)):
            raise ValueError('quality limits must be finite')
        if not 8<=self.min_face_pixels<=1000 or not 0<=self.min_brightness<self.max_brightness<=255:
            raise ValueError('invalid quality size/brightness configuration')
        if self.min_blur<0 or self.min_contrast<0 or not 0<=self.max_dark_fraction<=1 or not 0<=self.max_bright_fraction<=1:
            raise ValueError('invalid quality blur/contrast/fraction configuration')
        if not (0<self.max_abs_yaw<=90 and 0<self.max_abs_pitch<=90 and 0<self.max_abs_roll<=180 and 0<self.max_reprojection_error<=1):
            raise ValueError('invalid pose quality limits')


def quality_report(image,points,box=None,config=None):
    config=config if isinstance(config,QualityConfig) else QualityConfig(**(config or {}))
    report=dict(ok=False,reasons=[],brightness=0.,blur=0.,contrast=0.,pose=None,score=0.)
    if image is None or image.size==0:report['reasons'].append('empty_image');return report
    try:points=np.asarray(points,dtype=np.float64)
    except (ValueError,TypeError):
        report['reasons'].append('invalid_dense_landmarks');return report
    if points.ndim!=2 or points.shape[0]<468 or points.shape[1] not in (2,3) or not np.isfinite(points).all():
        report['reasons'].append('invalid_dense_landmarks');return report
    h,w=image.shape[:2]
    if box is None:
        low=np.min(points[:468,:2],axis=0);high=np.max(points[:468,:2],axis=0)
        box=(*low,*(high-low))
    x,y,bw,bh=map(float,box)
    if not all(math.isfinite(n) for n in (x,y,bw,bh)) or bw<=0 or bh<=0:
        report['reasons'].append('invalid_face_box');return report
    x1=max(0,int(math.floor(x)));y1=max(0,int(math.floor(y)))
    x2=min(w,int(math.ceil(x+bw)));y2=min(h,int(math.ceil(y+bh)))
    if x2<=x1 or y2<=y1:report['reasons'].append('face_outside_image');return report
    if min(x2-x1,y2-y1)<config.min_face_pixels:report['reasons'].append('face_too_small')
    gray=image[y1:y2,x1:x2]
    if gray.ndim==3:gray=cv2.cvtColor(gray,cv2.COLOR_BGR2GRAY)
    gray=cv2.resize(gray,(112,112),interpolation=cv2.INTER_AREA)
    report.update(brightness=float(gray.mean()),blur=float(cv2.Laplacian(gray,cv2.CV_32F).var()),contrast=float(gray.std()))
    if not config.min_brightness<=report['brightness']<=config.max_brightness:report['reasons'].append('bad_lighting')
    if float(np.mean(gray<15))>config.max_dark_fraction or float(np.mean(gray>245))>config.max_bright_fraction:report['reasons'].append('clipped_lighting')
    if report['blur']<config.min_blur:report['reasons'].append('blurred')
    if report['contrast']<config.min_contrast:report['reasons'].append('low_contrast')
    try:
        fives=five_points(points);eye_span=float(np.linalg.norm(fives[1]-fives[0]))
        mouth_span=float(np.linalg.norm(fives[4]-fives[3]))
        eye_mouth=float(np.linalg.norm(fives[:2].mean(axis=0)-fives[3:].mean(axis=0)))
        if not eye_span>=8 or not .20<=mouth_span/max(eye_span,1e-6)<=1.25 or not .25<=eye_mouth/max(eye_span,1e-6)<=1.9:
            report['reasons'].append('invalid_face_geometry')
        pose=estimate_pose(points,image.shape);report['pose']=pose
        if abs(pose['yaw'])>config.max_abs_yaw or abs(pose['pitch'])>config.max_abs_pitch or abs(pose['roll'])>config.max_abs_roll:
            report['reasons'].append('pose_too_large')
        if pose['reprojection_error']>config.max_reprojection_error:report['reasons'].append('pose_inconsistent')
    except (ValueError,cv2.error,np.linalg.LinAlgError):report['reasons'].append('pose_failed')
    report['ok']=not report['reasons']
    if report['ok']:
        report['score']=float(min(1.,report['blur']/max(1.,config.min_blur*4))*min(1.,min(bw,bh)/120.))
    return report
