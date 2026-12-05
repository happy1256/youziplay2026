"""Opt-in, sustained-quality prompts with a long global cooldown."""
import math
import threading
import time

PHRASES={'far':'请靠近镜头。','pose':'请正对镜头。'}

def quality_issue(samples):
    if not samples or any(bool(getattr(s,'quality',{}).get('ok',False)) for s in samples):return None
    reasons=[set(getattr(s,'quality',{}).get('reasons',[])) for s in samples]
    if all('face_too_small' in r for r in reasons):return 'far'
    if any(r.intersection({'pose_too_large','pose_inconsistent','pose_failed'}) for r in reasons):return 'pose'
    return None

class HintPolicy:
    def __init__(self,interval=120.,dwell=2.5):
        self.interval=max(60.,float(interval));self.dwell=dwell;self.candidate=None;self.since=0.
        self.last=-1e9;self.next_attempt=0.
    def choose(self,issue,now,eligible=True):
        if not eligible or issue not in PHRASES:self.candidate=None;return None
        if issue!=self.candidate:self.candidate=issue;self.since=now;return None
        return issue if now-self.since>=self.dwell and now-self.last>=self.interval and now>=self.next_attempt else None
    def attempted(self,now,accepted):
        self.next_attempt=now+5.
        if accepted:self.last=now

class RecognitionHints:
    def __init__(self,app):
        self.app=app;self.policy=HintPolicy();self._stop=threading.Event();self._thread=None
        self._generation=0;self._lock=threading.Lock();self._error='';self._enabled=False
        from .recognition_hint_cache import RecognitionHintCache
        self.cache=RecognitionHintCache(app.config.root_dir()/'data/voice/recognition-hints')
    def start(self):
        if self._thread and self._thread.is_alive():return
        self._stop.clear();self._thread=threading.Thread(target=self._run,name='recognition-hints',daemon=True);self._thread.start()
    def changed(self):
        with self._lock:self._generation+=1;self.policy.candidate=None
        if not self.app.config.tts.recognition_hints_enabled:self.app.tts.cancel_advisory()
    def snapshot(self):
        return dict(enabled=bool(self.app.config.tts.recognition_hints_enabled),error=self._error or self.cache.error,interval=self.app.config.tts.recognition_hint_interval_seconds)
    def _busy(self):
        if getattr(self.app,'_startup_phase','complete')!='complete':return True
        stage=self.app.dialog.snapshot().get('stage','待命')
        return self.app.tts.busy or stage not in ('待命','错误') or bool(self.app.audio_level().get('speaking'))
    def _run(self):
        from core.scheduling import set_current_thread_nice
        set_current_thread_nice(8)
        while not self._stop.wait(.4):
            try:
                now=time.monotonic();enabled=bool(self.app.config.tts.recognition_hints_enabled)
                reader=getattr(self.app.vision,'latest_landmark_sample',None)
                if not enabled or reader is None:
                    self.policy.choose(None,now,False);continue
                generation=self._generation
                idle=lambda generation=generation:(not self._stop.is_set() and generation==self._generation and
                    self.app.config.tts.recognition_hints_enabled and not self._busy())
                if idle():
                    # Only prepared WAVs can become prompts. The two-item idle
                    # prewarm is separate from the formal reply synthesis queue.
                    for phrase in PHRASES.values():
                        if self.cache.ready_or_warm(self.app.tts,phrase,idle) is None:break
                samples,age,stale,_seq,_shape=reader()
                fresh=not stale and math.isfinite(age) and 0<=age<=300
                self.policy.interval=max(60.,float(self.app.config.tts.recognition_hint_interval_seconds))
                candidate=self.policy.choose(quality_issue(samples) if fresh else None,now,not self._busy())
                if candidate:
                    generation=self._generation
                    def valid(generation=generation,created=now,candidate=candidate):
                        current,current_age,current_stale,_id,_dimensions=reader()
                        return (not current_stale and math.isfinite(current_age) and 0<=current_age<=300 and quality_issue(current)==candidate and
                            not self._stop.is_set() and generation==self._generation and
                            # Allow the cached short WAV to finish at the slow
                            # end of the speed slider; current quality, speech
                            # and cancellation are still checked throughout.
                            self.app.config.tts.recognition_hints_enabled and time.monotonic()-created<=8. and
                            self.app.dialog.snapshot().get('stage') in ('待命','错误') and
                            not bool(self.app.audio_level().get('speaking')))
                    path=self.cache.ready_or_warm(self.app.tts,PHRASES[candidate],idle)
                    accepted=path is not None and self.app.tts.enqueue_advisory(PHRASES[candidate],valid,path=path)
                    self.policy.attempted(now,accepted)
                self._error=''
            except Exception as exc:self._error='识别语音提示暂不可用：'+str(exc)
    def stop(self):
        self._stop.set();self._generation+=1;self.app.tts.cancel_advisory()
        self.cache.close()
        if self._thread:self._thread.join(timeout=.3)
