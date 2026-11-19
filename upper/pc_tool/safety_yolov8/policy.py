"""Load-aware sampling and per-object confirmation, independent of model/UI."""
import math,time

def iou(a,b):
    x=max(0.,min(a[2],b[2])-max(a[0],b[0]));y=max(0.,min(a[3],b[3])-max(a[1],b[1]))
    inter=x*y
    return inter/max(1e-12,(a[2]-a[0])*(a[3]-a[1])+(b[2]-b[0])*(b[3]-b[1])-inter)

class LoadSampler:
    def __init__(self,cfg):
        self.c=cfg;self.last_uid=None;self.frames=0;self.last_sent=-1e9
        self.cpu_paused=False;self.face_paused_until=0.;self.baseline_fps=None
        self.reason='starting';self.stride=cfg['default_stride'];self.face_bad_count=0
        self.last_face_version=None

    def choose(self,cpu,face=None,now=None):
        now=time.monotonic() if now is None else now;c=self.c
        if cpu is not None and (not math.isfinite(cpu) or not 0<=cpu<=1):cpu=1.
        if cpu is not None and cpu>c['cpu_pause']:self.cpu_paused=True
        elif self.cpu_paused and cpu is not None and cpu<c['cpu_resume']:self.cpu_paused=False
        if self.cpu_paused:self.reason='cpu_over_90_percent';return None
        if face and face.get('faces',0)>0 and face.get('analyzed_frames',0)>3 and face.get('analyzed_frames')!=self.last_face_version:
            # Polling the same analyzer status must not count as new evidence.
            self.last_face_version=face['analyzed_frames']
            fps=float(face.get('detect_fps',0.));cost=float(face.get('detect_ms',0.))
            if self.baseline_fps is None and fps>0:self.baseline_fps=fps
            bad=(cost>c['face_latency_budget_ms'] or self.baseline_fps and fps>0 and fps<self.baseline_fps*c['face_min_fps_ratio'])
            self.face_bad_count=self.face_bad_count+1 if bad else 0
            if self.face_bad_count>=3:self.face_paused_until=now+c['face_pause_seconds'];self.face_bad_count=0
        if now<self.face_paused_until:self.reason='protecting_face_latency';return None
        self.stride=c['low_load_stride'] if cpu is not None and cpu<c['cpu_low'] else c['high_load_stride'] if cpu is not None and cpu>c['cpu_high'] else c['default_stride']
        self.reason='sampling';return self.stride

    def offer(self,uid,cpu=None,face=None,now=None):
        now=time.monotonic() if now is None else now
        stride=self.choose(cpu,face,now)
        if uid==self.last_uid:return False
        self.last_uid=uid;self.frames+=1
        return bool(stride and self.frames%stride==0 and now-self.last_sent>=1./self.c['max_fps'])

    def sent(self,now):self.last_sent=now

class Confirmations:
    def __init__(self,cfg):self.c=cfg;self.tracks=[];self.last_frame=None;self.next_id=1;self.cooldowns={};self.review_cooldowns={}

    def update(self,detections,frame_id,captured_at,now=None):
        now=time.monotonic() if now is None else now
        if frame_id==self.last_frame:return []
        self.last_frame=frame_id
        active=[t for t in self.tracks if 0<=captured_at-t['captured_at']<=self.c['confirmation_gap_seconds']]
        used=set();new=[];events=[]
        for item in sorted(detections,key=lambda d:d['confidence'],reverse=True):
            matches=[(iou(item['box'],t['box']),index,t) for index,t in enumerate(active)
                     if index not in used and t['class_id']==item['class_id'] and bool(t.get('review'))==bool(item.get('review'))]
            overlap,index,prior=max(matches,key=lambda x:x[0]) if matches else (0.,-1,None)
            if overlap>=self.c['confirmation_iou']:
                used.add(index);run=prior['run']+1;track_id=prior['track_id']
                first_at=prior.get('first_at',prior['captured_at'])
            else:run=1;track_id=self.next_id;self.next_id+=1
            if overlap<self.c['confirmation_iou']:first_at=captured_at
            track=dict(item,run=run,track_id=track_id,captured_at=captured_at,
                       first_at=first_at,confirmed=run>=self.c['confirmation_frames'] and
                       captured_at-first_at>=self.c['confirmation_seconds'])
            new.append(track)
            cooldowns=self.review_cooldowns if item.get('review') else self.cooldowns
            if track['confirmed'] and now-cooldowns.get(item['class_id'],-1e9)>=self.c['cooldown_seconds']:
                cooldowns[item['class_id']]=now;events.append(dict(track))
        self.tracks=new
        return events
