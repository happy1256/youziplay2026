"""Three-line app integration: low-cost feeder, supervisor and render adapter."""
import atexit,hashlib,json,logging,os,signal,subprocess,sys,tempfile,threading,time,uuid,weakref
from pathlib import Path
from .config import load_config
from .ipc import FrameSlot,atomic_json,read_json
from .policy import LoadSampler
from .resources import CpuLoad,Quota
from core.scheduling import set_current_thread_nice

LOG=logging.getLogger('guard.safety')

class DisabledSafety:
    def __init__(self,reason):self.reason=reason
    def close(self):pass
    def status(self):return {'stage':'disabled','message':self.reason}

class RenderHooks:
    """Only already-resized display pixels are annotated, never camera pixels."""
    bridges=weakref.WeakValueDictionary();original=None;cls=None;method=None
    @classmethod
    def attach(cls,bridge):
        from app.ui.base import PreviewRenderer
        if cls.original is None:
            cls.cls=PreviewRenderer
            if hasattr(PreviewRenderer,'_compose_bgr'):
                cls.method='_compose_bgr';cls.original=PreviewRenderer._compose_bgr
                def render(renderer,*args,**kwargs):
                    picture,plan=cls.original(renderer,*args,**kwargs)
                    handler=cls.bridges.get(id(renderer.cfg))
                    if handler is not None:
                        try:handler.draw(picture,plan)
                        except Exception:LOG.exception('Safety overlay skipped; original renderer continues')
                    return picture,plan
                cls.wrapper=render;PreviewRenderer._compose_bgr=render
            else:
                # Compatibility for older/minimal renderers used by tests.
                cls.method='_blit';cls.original=PreviewRenderer._blit
                def render(renderer,picture):
                    handler=cls.bridges.get(id(renderer.cfg))
                    if handler is not None:
                        try:handler.draw(picture,renderer.last_plan)
                        except Exception:LOG.exception('Safety overlay skipped; original renderer continues')
                    return cls.original(renderer,picture)
                cls.wrapper=render;PreviewRenderer._blit=render
        cls.bridges[id(bridge.app.config.ui)]=bridge

    @classmethod
    def detach(cls,bridge):
        cls.bridges.pop(id(bridge.app.config.ui),None)
        if not cls.bridges and cls.original is not None:
            if getattr(cls.cls,cls.method) is cls.wrapper:setattr(cls.cls,cls.method,cls.original)
            cls.original=None;cls.cls=None;cls.method=None

class SafetyBridge:
    def __init__(self,app,path=None):
        self.app=app;self.cfg=load_config(app.config.root_dir(),path)
        self.stop=threading.Event();self.lock=threading.Lock();self.closed=False
        self.state={'stage':'starting','message':'Starting isolated safety process','offered':0,'dropped':0}
        self.result={};self.process=None;self.quota=None;self.slot=None;self.folder=None
        self.sampler=LoadSampler(self.cfg);self.cpu=CpuLoad();self.restarts=0;self.started=0.
        self.lowered_memory=False;self.last_persist=0.;self.log_handle=None
        self.root=Path(self.cfg['_root']);self.status_path=self.root/'logs/safety-controller.json'
        self.status_path.parent.mkdir(exist_ok=True)
        if not self.cfg['enabled']:
            self.state.update(stage='disabled',message='Safety detection disabled in configuration');return
        RenderHooks.attach(self)
        self.thread=threading.Thread(target=self._run,name='safety-feeder',daemon=True);self.thread.start()
        atexit.register(self.close)

    def _set(self,**values):
        with self.lock:self.state.update(values)

    def status(self):
        with self.lock:state=dict(self.state)
        worker=state.get('worker') or {}
        for key in ('providers','inference_ms','processed'):
            state[key]=worker.get(key,state.get(key))
        state['restarts']=self.restarts if hasattr(self,'restarts') else 0
        return state

    def _spawn(self):
        token='campus-yolo-%d-%s'%(os.getpid(),uuid.uuid4().hex[:10])
        self.quota=Quota(self.cfg,token)
        try:self.quota.create()
        except Exception:
            self.quota.close();raise
        self.folder=Path('/dev/shm' if Path('/dev/shm').is_dir() else tempfile.gettempdir())/token
        self.folder.mkdir(mode=0o700)
        self.slot=FrameSlot(self.folder,self.cfg['frame_max_width']*self.cfg['frame_max_height']*3,True)
        logs=self.root/'logs/safety';logs.mkdir(exist_ok=True)
        self.log_handle=(logs/'worker.log').open('ab',buffering=0)
        from .cann import cann_env
        env=cann_env(os.environ.copy())
        _pp=env.get('PYTHONPATH','')
        env.update(PYTHONPATH=str(self.root)+(':'+_pp if _pp else ''),OMP_NUM_THREADS='2',OPENBLAS_NUM_THREADS='2',MKL_NUM_THREADS='2')
        self.process=subprocess.Popen([sys.executable,'-m','safety_yolov8.worker','--root',str(self.root),
            '--config',self.cfg['_config_path'],'--run-dir',str(self.folder)],cwd=self.root,env=env,
            stdin=subprocess.DEVNULL,stdout=self.log_handle,stderr=subprocess.STDOUT,start_new_session=True)
        try:
            self.quota.attach(self.process.pid)
            atomic_json(self.folder/'quota-admitted.json',dict(pid=self.process.pid,hard_quota=True,
                quota=self.quota.snapshot()))
        except Exception:
            self._end_worker();raise
        self.started=time.monotonic();self.lowered_memory=False
        self._set(stage='starting',pid=self.process.pid,quota=self.quota.snapshot(),message='Worker admitted under hard quota')

    def _end_worker(self):
        if self.process is not None:
            if self.quota:
                try:self.quota.pause(False)
                except ProcessLookupError:pass
            if self.folder:
                try:(self.folder/'stop').touch()
                except OSError:pass
            if self.process.poll() is None:
                self.process.terminate()
                try:self.process.wait(timeout=1.5)
                except subprocess.TimeoutExpired:
                    try:os.killpg(self.process.pid,signal.SIGKILL)
                    except ProcessLookupError:pass
                    self.process.wait(timeout=2)
        if self.quota:self.quota.close()
        self.process=None;self.quota=None
        if self.slot:
            try:self.slot.close()
            except (OSError,BufferError):pass
            self.slot=None
        if self.log_handle:self.log_handle.close();self.log_handle=None
        # Only this instance's generated IPC directory is removed, no recursive delete.
        if self.folder and self.folder.exists():
            outbox=self.folder/'outbox'
            if outbox.exists():
                for p in outbox.glob('*.json'):p.unlink(missing_ok=True)
                try:outbox.rmdir()
                except OSError:pass
            for p in self.folder.iterdir():
                if p.is_file():p.unlink(missing_ok=True)
            try:self.folder.rmdir()
            except OSError:pass
        self.folder=None

    def _pick_threat(self,result,now):
        """从最新结果里选一个新鲜、已确认的刀具框，返回原图像素中心。

        safety worker 的 detections 已经是确认后的 tracks，box 在原图像素坐标。
        这里只挑置信度最高的一个，交给 control 做“刀具次之”的仲裁。
        """
        stamp=result.get('captured_at',0.)
        if not 0<=now-stamp<=self.cfg.get('max_result_age_seconds',2.0):
            return None
        best=None
        for detection in result.get('detections',[]):
            box=detection.get('box')
            if not box or len(box)!=4:continue
            conf=float(detection.get('confidence',0.))
            if best is None or conf>best[0]:
                cx=(float(box[0])+float(box[2]))/2.0
                cy=(float(box[1])+float(box[3]))/2.0
                best=(conf,cx,cy,int(detection.get('class_id',-1)))
        if best is None:return None
        return best[1],best[2],best[3]

    def _push_threat(self,result,now):
        # Optional metadata only. Control never drives the gimbal from weapons.
        if not self.cfg.get('track_threat',False):return
        control=getattr(self.app,'control',None)
        if control is None or not hasattr(control,'set_threat_target'):return
        threat=self._pick_threat(result,now)
        if threat is None:return
        try:control.set_threat_target(threat[0],threat[1],threat[2])
        except Exception:LOG.exception('Push threat target to control failed; face tracking unaffected')

    def _alerts(self,paused):
        if not self.folder:return
        pending=[(path,read_json(path)) for path in (self.folder/'outbox').glob('*.json')]
        def priority(item):
            event=item[1] or {};name=str(event.get('class_name',''))
            return (0 if name in ('pistol','gun','firearm') else 1,event.get('captured_at',0))
        for path,event in sorted(pending,key=priority)[:8]:
            if not event:continue
            data=getattr(self.app,'data',None)
            if data is not None:
                try:
                    if not event.get('event_id'):raise ValueError('Safety event_id missing')
                    if not data.has_event(event['event_id']):
                        if not data.add_event(kind=event.get('kind','weapon'),
                            name=event.get('display_name',event.get('class_name','疑似危险目标')),
                            score=float(event.get('confidence',0.)),snap_path=event.get('image_path'),
                            event_id=event['event_id']):continue
                except Exception:
                    LOG.exception('Safety database write failed; keeping outbox for retry');continue
            if event.get('kind')=='weapon_review':
                path.unlink(missing_ok=True);continue
            age=time.monotonic()-event['captured_at']
            if age<0 or age>self.cfg['alert_max_age_seconds']:
                path.unlink(missing_ok=True);continue
            if paused:continue
            if time.monotonic()-getattr(self,'_last_notice_at',-1e9)<2.:continue
            if not self.cfg['speak_when_tts_busy'] and self.app.tts.busy:continue
            try:
                alerts=getattr(self.app,'alerts',None)
                if alerts is not None:
                    text=alerts.phrase_for(event.get('class_id',-1)) or event['phrase']
                    accepted=alerts.play(self.app.tts,event.get('class_id',-1),text)
                else:
                    enqueue=getattr(self.app.tts,'enqueue_alert',None)
                    accepted=enqueue(text=event['phrase']) if enqueue else self.app.tts.enqueue(event['phrase'])
                if accepted:
                    self._last_notice_at=time.monotonic()
                    path.unlink(missing_ok=True)
                    self._set(last_alert_class=event['class_id'],last_alert_at=time.monotonic())
            except Exception:LOG.exception('Existing TTS rejected safety alert; face/dialogue continue')

    def _run(self):
        set_current_thread_nice(5)
        try:
            self._spawn();last_poll=0.;last_uid=None;seq=0
            # Safety accepts at most 2 fps. A 40ms controller cadence still
            # observes every useful exposure without waking the Python/GIL 67Hz.
            while not self.stop.wait(.04):
                now=time.monotonic()
                if self.process.poll() is not None:
                    state=read_json(self.folder/'worker-status.json',{})
                    reason=state.get('message','Safety worker exited')
                    self._set(stage='degraded',message=reason)
                    self._end_worker()
                    if self.restarts>=self.cfg['restart_limit']:return
                    self.restarts+=1
                    if self.stop.wait(self.cfg['restart_backoff_seconds']):return
                    self._spawn();last_uid=None;continue
                worker=read_json(self.folder/'worker-status.json',{}) if now-last_poll>=self.cfg['status_poll_seconds'] else None
                if worker is not None:
                    last_poll=now
                    face=self.app.vision.status()
                    cpu=self.cpu.read();stride=self.sampler.choose(cpu,face,now)
                    self.quota.pause(stride is None)
                    stage=worker.get('stage','starting')
                    if stage=='ready' and not self.lowered_memory:
                        self.quota.limit_runtime_memory();self.lowered_memory=True
                    self._set(stage='paused' if stride is None else stage,
                        message=self.sampler.reason if stride is None else worker.get('message','Starting'),
                        worker=worker,cpu_load=cpu,stride=stride,quota=self.quota.snapshot(),
                        face_fps=face.get('detect_fps'),face_ms=face.get('detect_ms'))
                    result=read_json(self.folder/'results.json',{})
                    with self.lock:self.result=result
                    if stride is not None:self._push_threat(result,now)
                    if stage in ('ready','error') and now-worker.get('updated_at',now)>self.cfg['worker_timeout_seconds'] and stride is not None:
                        LOG.error('Safety inference watchdog expired');self.process.kill();continue
                    if stage not in ('ready','error') and now-self.started>self.cfg['startup_timeout_seconds'] and stride is not None:
                        LOG.error('Safety startup watchdog expired');self.process.kill();continue
                    self._alerts(stride is None)
                    if now-self.last_persist>=1:
                        atomic_json(self.status_path,self.status());self.last_persist=now
                state=self.status()
                if state['stage']!='ready':continue
                if hasattr(self.app.camera,'latest_sample'):
                    frame,age,uid=self.app.camera.latest_sample()
                else:
                    frame,age=self.app.camera.latest_with_age();uid=id(frame)
                if frame is None or age>self.cfg['max_input_age_seconds'] or uid==last_uid:continue
                last_uid=uid;seq+=1
                if not self.sampler.offer(uid,state.get('cpu_load'),None,now):continue
                if frame.shape[0]>self.cfg['frame_max_height'] or frame.shape[1]>self.cfg['frame_max_width']:
                    self._set(message='Camera exceeds bounded safety buffer; face unaffected');continue
                accepted=self.slot.offer(frame,seq,now-age)
                if accepted:self.sampler.sent(now)
                self._set(offered=state.get('offered',0)+int(accepted),dropped=state.get('dropped',0)+int(not accepted))
        except Exception as exc:
            LOG.exception('Safety disabled in isolation')
            self._set(stage='degraded',message=str(exc))
            try:atomic_json(self.status_path,self.status())
            except Exception:pass
        finally:self._end_worker()

    def draw(self,picture,plan):
        if not self.cfg['draw_enabled'] or plan is None:return
        import cv2
        with self.lock:result=self.result;state=dict(self.state)
        now=time.monotonic();stamp=result.get('captured_at',0.)
        if state['stage'] not in ('ready',) or not 0<=now-stamp<=self.cfg['max_result_age_seconds']:return
        height,width=picture.shape[:2]
        for detection in result.get('detections',[]):
            x1,y1,x2,y2=detection['box']
            x,y,w,h=plan.map_box((x1,y1,x2-x1,y2-y1))
            a,b=max(0,x),max(0,y);c,d=min(width-1,x+w),min(height-1,y+h)
            if c<=a or d<=b:continue
            cv2.rectangle(picture,(a,b),(c,d),(0,0,255),2)
            text='%s %.2f'%(detection['display_name'],detection['confidence'])
            if now-stamp>.5:text+=' %.1fs'%(now-stamp)
            try:
                from app.services.vision import _text_tile,_blit_tile
                tile=_text_tile(text,(0,0,255),max(12,width//42))
                if tile is not None:_blit_tile(picture,tile,a,max(0,b-20))
                else:raise ValueError('font unavailable')
            except Exception:
                cv2.putText(picture,'%s %.2f'%(detection['class_name'],detection['confidence']),
                    (a,max(12,b-4)),cv2.FONT_HERSHEY_SIMPLEX,.5,(0,0,255),1,cv2.LINE_AA)

    def close(self):
        if self.closed:return
        self.closed=True;self.stop.set()
        try:
            thread=getattr(self,'thread',None)
            if thread and thread is not threading.current_thread():thread.join(timeout=4)
            if not thread or not thread.is_alive():self._end_worker()
        except Exception:LOG.exception('Safety cleanup failed; app shutdown continues')
        finally:RenderHooks.detach(self)

def attach_safety(app,path=None):
    try:return SafetyBridge(app,path)
    except Exception as exc:
        LOG.exception('Optional safety attachment failed; original app continues')
        return DisabledSafety(str(exc))
