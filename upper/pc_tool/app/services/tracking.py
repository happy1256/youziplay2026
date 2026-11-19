"""Keep following the nearby face when another, larger face enters the image."""
import math
from core.protocol import c30d


class CenteringError:
    """Fresh source-frame centers -> 320-wide X-right/Y-up wire errors.

    Raw geometry decides stop/crossing; smoothing never carries an old-side
    command across the target. After stopping, 25% hysteresis rejects jitter.
    """
    def __init__(self):self.active=[True,True]
    def reset(self):self.active=[True,True]
    def update(self,raw_center,smooth_center,shape,cfg):
        height,width=shape
        if min(height,width)<=0:raise ValueError('Invalid tracking source dimensions')
        raw=(raw_center[0]/width-cfg.target_x,cfg.target_y-raw_center[1]/height)
        scale=c30d.VISION_IMG_W/width
        raw_px=((raw_center[0]-cfg.target_x*width)*scale,(cfg.target_y*height-raw_center[1])*scale)
        smooth_px=((smooth_center[0]-cfg.target_x*width)*scale,(cfg.target_y*height-smooth_center[1])*scale)
        result=[]
        for axis,(tolerance,sign) in enumerate(zip((cfg.tolerance_x,cfg.tolerance_y),(cfg.pan_sign,cfg.tilt_sign))):
            threshold=tolerance*(1.0 if self.active[axis] else 1.25)
            self.active[axis]=abs(raw[axis])>threshold
            value=smooth_px[axis] if smooth_px[axis]*raw_px[axis]>0 else raw_px[axis]
            result.append(value*sign if self.active[axis] else 0.)
        return tuple(result),raw


class DivergenceGuard:
    """Telemetry only: a walking person must not automatically disable tracking."""
    def __init__(self):self.rows=[]
    def reset(self):self.rows=[]
    def update(self,x,y):
        self.rows=(self.rows+[(float(x),float(y))])[-4:]
        if len(self.rows)<4:return False
        for axis in (0,1):
            values=[row[axis] for row in self.rows]
            if min(values)*max(values)<=0:continue
            errors=[abs(value) for value in values]
            if min(errors)<.08:continue
            if errors[-1]-errors[0]>=.03 and all(b-a>=.004 for a,b in zip(errors,errors[1:])):
                return True
        return False


class LostTargetRecovery:
    """Hold one second before bounded search; stale vision never enables it."""
    def __init__(self,wait_seconds=1.,search_seconds=8.):
        self.wait_seconds=wait_seconds;self.search_seconds=search_seconds;self.lost_at=None

    def update(self,now,found,usable=True):
        if found:
            self.lost_at=None;return 'tracking'
        if not usable:
            self.lost_at=None;return 'vision_unavailable'
        if self.lost_at is None:self.lost_at=now
        elapsed=now-self.lost_at
        if elapsed<self.wait_seconds:return 'waiting'
        if elapsed<self.wait_seconds+self.search_seconds:return 'searching'
        return 'search_timeout'


class FaceTargetSelector:
    def __init__(self, lost_timeout=.8):
        self.box=None
        self.last_seen=0.
        self.lost_timeout=max(.1,float(lost_timeout))

    @staticmethod
    def center(box):
        x,y,w,h=box
        return x+w/2,y+h/2

    def choose(self, detections, now, shape):
        candidates=[d for d in detections if len(d.box)==4 and
                    all(math.isfinite(float(v)) for v in d.box) and d.box[2]>0 and d.box[3]>0]
        if not candidates: return None
        if any(getattr(item,'geometry_id',0) for item in candidates):
            # Analyzer owns first-seen ordering and its one-second loss hold.
            # A visible newcomer cannot steal a temporarily missing primary.
            selected=next((item for item in candidates if getattr(item,'is_primary',False)),None)
            if selected is None:return None
            self.box=tuple(selected.box);self.last_seen=now
            return selected
        if self.box is None or now-self.last_seen>self.lost_timeout:
            selected=max(candidates,key=lambda d:d.box[2]*d.box[3])
        else:
            cx,cy=self.center(self.box)
            def distance(item):
                x,y=self.center(item.box)
                return math.hypot(x-cx,y-cy)
            selected=min(candidates,key=distance)
            radius=max(40.,max(self.box[2:])*1.25,min(shape)*.20)
            if distance(selected)>radius: return None
        self.box=tuple(selected.box)
        self.last_seen=now
        return selected
