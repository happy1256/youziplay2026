"""Version-safe cosine matching and independent, freshness-bounded face tracks.

No model or camera dependency: ``frame_id`` identifies a real camera exposure,
not a GUI refresh. Negative cosine values remain negative in diagnostics.
"""
from dataclasses import dataclass, field
import logging
import math
import time
from typing import Optional

import numpy as np

LOG = logging.getLogger('guard.denseface.matching')
FEATURE_DIM = 128


def normalize_vector(vector, dimension=FEATURE_DIM):
    result = np.asarray(vector, dtype=np.float32).reshape(-1)
    if result.size != dimension or not np.isfinite(result).all():
        raise ValueError('feature must contain %d finite values' % dimension)
    norm = float(np.linalg.norm(result))
    if not math.isfinite(norm) or norm <= 1e-12:
        raise ValueError('zero or non-finite feature')
    return np.ascontiguousarray(result / norm)


def cosine_similarity(first, second):
    return float(np.clip(np.dot(normalize_vector(first), normalize_vector(second)), -1., 1.))


@dataclass(frozen=True)
class MatchConfig:
    low: float = .25
    mid: float = .363
    high: float = .50
    margin: float = .06
    high_frames: int = 3
    medium_frames: int = 5
    unknown_frames: int = 3
    ttl: float = .8
    association_iou: float = .20
    center_distance: float = .65
    continuity_cosine: float = .30
    conflict_margin: float = .04

    def __post_init__(self):
        if not all(math.isfinite(float(x)) for x in (self.low,self.mid,self.high,self.margin,
                self.ttl,self.association_iou,self.center_distance,self.continuity_cosine,self.conflict_margin)):
            raise ValueError('matching configuration must be finite')
        if not -1 < self.low < self.mid < self.high <= 1:
            raise ValueError('require -1 < low < mid < high <= 1')
        if not 0 <= self.margin <= 1 or not 0 <= self.conflict_margin <= 1:
            raise ValueError('invalid cosine margin')
        counts=(self.high_frames,self.medium_frames,self.unknown_frames)
        if any(not isinstance(n,int) or isinstance(n,bool) or n < 3 for n in counts):
            raise ValueError('identity and stranger confirmation require at least 3 frames')
        if self.medium_frames < self.high_frames or self.ttl <= 0 or self.center_distance <= 0:
            raise ValueError('invalid temporal matching configuration')
        if not 0 <= self.association_iou <= 1 or not -1 <= self.continuity_cosine <= 1:
            raise ValueError('invalid association gate')


def box_iou(a, b):
    ax,ay,aw,ah = a; bx,by,bw,bh = b
    intersection=max(0.,min(ax+aw,bx+bw)-max(ax,bx))*max(0.,min(ay+ah,by+bh)-max(ay,by))
    return intersection/max(1e-12,aw*ah+bw*bh-intersection)


def _distance(a,b):
    ax,ay,aw,ah=a;bx,by,bw,bh=b
    return math.hypot(ax+aw/2-bx-bw/2,ay+ah/2-by-bh/2)/max(1.,math.hypot(aw,ah),math.hypot(bw,bh))


@dataclass
class _Track:
    id: int
    box: tuple
    last_seen: float
    vector: Optional[np.ndarray] = None
    candidate: str = ''
    candidate_run: int = 0
    high_run: int = 0
    unknown_run: int = 0
    geometry_id: Optional[int] = None

    def reset_votes(self):
        self.candidate='';self.candidate_run=0;self.high_run=0;self.unknown_run=0


class TemporalMatcher:
    """Each result belongs to one input detection in the same order.

    detections: dictionaries with ``box=(x,y,w,h)``, ``vector`` (128 values),
    and optional ``quality_ok``. Profiles contain owner_id/name/vector and an
    optional descriptor. A supplied descriptor excludes other feature spaces.
    ``owner_id`` is populated only after confirmation; ``candidate_owner_id``
    is diagnostic and must not be treated as a confirmed identity.
    """
    def __init__(self, config=None):
        self.config=config if isinstance(config,MatchConfig) else MatchConfig(**(config or {}))
        self.tracks={};self.next_id=1;self.last_frame_id=None;self.last_results=[];self.last_now=None
        self._gallery_signature=None

    def reset(self):
        self.tracks.clear();self.last_frame_id=None;self.last_results=[];self.last_now=None
        self._gallery_signature=None

    def _gallery(self, profiles, descriptor):
        result=[]
        for profile in profiles:
            if descriptor is not None and profile.get('descriptor',descriptor)!=descriptor:
                continue
            try:
                vector=normalize_vector(profile['vector'])
                owner=str(profile['owner_id'])
                if not owner:raise ValueError('empty owner ID')
                result.append((owner,str(profile.get('name','')),vector))
            except (ValueError,KeyError,TypeError) as exc:
                LOG.warning('gallery_feature_rejected owner=%s error=%s',profile.get('owner_id','?'),exc)
        return result

    def update(self, detections, profiles, frame_id, now=None, descriptor=None):
        if frame_id is None:raise ValueError('frame_id must identify a unique camera exposure')
        now=time.monotonic() if now is None else float(now)
        if not math.isfinite(now):raise ValueError('now must be finite')
        if self.last_now is not None and now < self.last_now:self.reset()
        gallery=self._gallery(profiles,descriptor)
        signature=(descriptor,tuple(sorted((owner,name,vector.tobytes()) for owner,name,vector in gallery)))
        if self._gallery_signature is not None and signature!=self._gallery_signature:
            # Deletion, re-enrollment or a model swap revokes cached identities
            # immediately, even if the camera is still showing the same exposure.
            self.reset()
        self._gallery_signature=signature
        self.tracks={key:t for key,t in self.tracks.items() if 0 <= now-t.last_seen <= self.config.ttl}
        if frame_id==self.last_frame_id:
            # A cached exposure may be displayed repeatedly; it is not new evidence.
            if self.last_now is not None and now-self.last_now<=self.config.ttl:
                return [dict(r) for r in self.last_results]
            return [dict(r,state='pending',owner_id='',name='',reason='stale_exposure') for r in self.last_results]
        self.last_frame_id=frame_id;self.last_now=now
        prepared=[]
        for detection in detections:
            box=tuple(float(v) for v in detection['box'])
            if len(box)!=4 or not all(math.isfinite(v) for v in box) or min(box[2:])<=0:
                raise ValueError('detection box must be finite with positive width/height')
            vector=None
            if detection.get('quality_ok',True) and detection.get('vector') is not None:
                try:vector=normalize_vector(detection['vector'])
                except (ValueError,TypeError) as exc:LOG.warning('query_feature_rejected error=%s',exc)
            prepared.append((box,vector))

        pairs=[]
        for i,(box,vector) in enumerate(prepared):
            for key,track in self.tracks.items():
                geometry_id=detections[i].get('geometry_id')
                if geometry_id and track.geometry_id and geometry_id!=track.geometry_id:continue
                overlap=box_iou(box,track.box);distance=_distance(box,track.box)
                scale=max(box[2]*box[3],track.box[2]*track.box[3])/max(1.,min(box[2]*box[3],track.box[2]*track.box[3]))
                if not (overlap>=self.config.association_iou or distance<=self.config.center_distance and scale<=2.5):continue
                appearance=float(np.dot(vector,track.vector)) if vector is not None and track.vector is not None else 0.
                score=overlap+.35*appearance-.05*distance
                pairs.append((score,i,key))
        pairs.sort(reverse=True)
        chosen={};used=set()
        for _,i,key in pairs:
            if i not in chosen and key not in used:chosen[i]=self.tracks[key];used.add(key)
        for key,track in self.tracks.items():
            if key not in used:track.reset_votes()
        for i,(box,vector) in enumerate(prepared):
            if i not in chosen:
                chosen[i]=_Track(self.next_id,box,now);self.tracks[self.next_id]=chosen[i];self.next_id+=1
            track=chosen[i]
            track.geometry_id=detections[i].get('geometry_id') or None
            if vector is not None and track.vector is not None and float(np.dot(vector,track.vector))<self.config.continuity_cosine:
                track.reset_votes()
            track.box=box;track.last_seen=now;track.vector=vector

        results=[];claims={}
        for i,(_,vector) in enumerate(prepared):
            output=dict(track_id=chosen[i].id,state='pending',owner_id='',name='',score=None,
                        margin=None,candidate_owner_id='',reason='waiting_for_consistent_frames')
            if vector is None:output['reason']='quality_or_feature_rejected'
            elif not gallery:output.update(state='database_pending',reason='no_compatible_enrolled_features')
            else:
                # Multiple samples for one owner are one identity, not runner-up rivals.
                by_owner={}
                for owner,name,stored in gallery:
                    score=float(np.clip(np.dot(vector,stored),-1.,1.))
                    if owner not in by_owner or score>by_owner[owner][0]:by_owner[owner]=(score,name)
                ranked=sorted(((v[0],k,v[1]) for k,v in by_owner.items()),reverse=True)
                score,owner,name=ranked[0];runner=ranked[1][0] if len(ranked)>1 else -1.
                output.update(score=score,margin=score-runner,candidate_owner_id=owner)
                output['_candidate_name']=name
                if score>=self.config.mid and score-runner>=self.config.margin:claims.setdefault(owner,[]).append((score,i))
            results.append(output)

        blocked={}
        for owner,group in claims.items():
            group.sort(reverse=True)
            if len(group)>1:
                if group[0][0]-group[1][0]<self.config.conflict_margin:
                    for _,i in group:blocked[i]='identity_collision'
                else:
                    for _,i in group[1:]:blocked[i]='identity_already_claimed_by_better_match'
        for i,output in enumerate(results):
            track=chosen[i];score=output['score'];name=output.pop('_candidate_name','')
            if score is None:track.reset_votes();continue
            if i in blocked:
                track.reset_votes();output.update(state='uncertain',reason=blocked[i]);continue
            if score<self.config.low:
                track.candidate='';track.candidate_run=0;track.high_run=0;track.unknown_run+=1
                if track.unknown_run>=self.config.unknown_frames:output.update(state='unknown',reason='consistently_below_low_threshold')
            elif score<self.config.mid or output['margin']<self.config.margin:
                track.reset_votes();output.update(state='uncertain',reason='score_or_identity_margin_inconclusive')
            else:
                owner=output['candidate_owner_id']
                if owner!=track.candidate:track.reset_votes();track.candidate=owner
                track.unknown_run=0;track.candidate_run+=1
                track.high_run=track.high_run+1 if score>=self.config.high else 0
                if track.high_run>=self.config.high_frames or track.candidate_run>=self.config.medium_frames:
                    output.update(state='owner',owner_id=owner,name=name,reason='temporally_confirmed')
            LOG.debug('track=%s state=%s candidate=%s best_cosine=%.6f margin=%.6f',
                      track.id,output['state'],output['candidate_owner_id'],score,output['margin'])
        self.last_results=[dict(r) for r in results]
        return results
