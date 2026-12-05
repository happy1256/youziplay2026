"""Opt-in local test socket over the running GUI's camera/control singletons.

No network listener, second camera, raw PWM, arbitrary execution or identity
templates. Automated tracking requires a renewed <=1s lease; lost clients stop.
"""
import json
import errno
import math
import os
from pathlib import Path
import socket
import socketserver
import stat
import threading
import time


class AcceptanceControl:
    def __init__(self,app,path,clock=time.monotonic):
        self.app=app;self.path=Path(path);self.clock=clock
        self.lock=threading.RLock();self.closed=False
        self.generation=0;self.deadline=0.;self.owned=False;self.pending=False;self.starting=False
        self.owned_thread=None
        self.stop_event=threading.Event()
        if self.path.exists() or self.path.is_symlink():
            if not stat.S_ISSOCK(self.path.lstat().st_mode):
                raise RuntimeError('验收路径被普通文件占用')
            # A live endpoint is never replaced by another GUI instance.
            probe=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM);probe.settimeout(.2)
            try:probe.connect(str(self.path))
            except OSError as exc:
                if exc.errno not in (errno.ECONNREFUSED,errno.ENOENT):
                    raise RuntimeError('验收接口当前无法确认是否空闲') from None
                self.path.unlink(missing_ok=True)
            else:raise RuntimeError('验收接口已在使用')
            finally:probe.close()
        self.path.parent.mkdir(parents=True,exist_ok=True)
        owner=self
        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                self.connection.settimeout(2)
                line=self.rfile.readline(16385)
                if not line or len(line)>16384:return
                try:
                    request=json.loads(line)
                    result=owner.dispatch(request)
                except Exception as exc:result={'ok':False,'error':str(exc)}
                try:self.wfile.write(json.dumps(result,ensure_ascii=False,allow_nan=False).encode()+b'\n')
                except (BrokenPipeError,ConnectionResetError):pass
        self.server=socketserver.ThreadingUnixStreamServer(str(self.path),Handler,bind_and_activate=False)
        self.server.daemon_threads=True
        self.server.server_bind()
        os.chmod(self.path,0o600)
        self.socket_identity=(self.path.stat().st_dev,self.path.stat().st_ino)
        self.server.server_activate()
        self.thread=threading.Thread(target=lambda:self.server.serve_forever(poll_interval=.05),name='acceptance-ipc',daemon=True)
        self.watchdog=threading.Thread(target=self._watch,name='acceptance-lease',daemon=True)
        self.thread.start();self.watchdog.start()

    def status(self):
        from .web import state_snapshot
        state=state_snapshot(self.app.camera,self.app.control,self.app)
        # Protocol JSON must not contain Infinity from a missing face source.
        if not math.isfinite(state['vision'].get('face_sample_age_ms',float('inf'))):
            state['vision']['face_sample_age_ms']=None
        vision_status=self.app.vision.status()
        for key in ('roi_active','detection_region','detection_width','long_range','threshold','identity_ms'):
            if key in vision_status:state['vision'][key]=vision_status[key]
        for key in ('primary_id','visible_geometry_ids','preview_source','roi_global_each_frame'):
            if key in vision_status:state['vision'][key]=vision_status[key]
        preview_reader=getattr(self.app.vision,'latest_preview_sample',None)
        if preview_reader:
            image,entries,age,stale,seq=preview_reader()
            state['preview']={'source_age_ms':age if math.isfinite(age) else None,'stale':bool(stale),
                'source_id':seq,'has_aligned_frame':image is not None,
                'faces':[dict(box=list(entry.box),geometry_id=entry.geometry_id,is_primary=entry.is_primary,
                              first_seen=entry.first_seen,is_owner=entry.is_owner) for entry in entries]}
        entries_reader=getattr(self.app.vision,'latest_detections',None)
        if entries_reader:
            entries,identity_age,identity_stale=entries_reader()
            state['identity']={'samples':[{
                'dense_state':str(getattr(entry,'dense_state','')),
                'score':float(getattr(entry,'score',0.)),
                'is_owner':bool(getattr(entry,'is_owner',False))} for entry in entries],
                'source_age_ms':identity_age if math.isfinite(identity_age) else None,
                'stale':bool(identity_stale)}
        reader=getattr(self.app.vision,'latest_landmark_sample',None)
        geometry=[]
        if reader:
            samples,age,stale,seq,shape=reader()
            for sample in samples:
                info={'box':list(map(int,sample.box)),
                      'quality_ok':bool(sample.quality.ok),
                      'reasons':list(sample.quality.get('reasons',[]))}
                try:
                    from denseface_upgrade.liveness import eye_aspect_ratio,LEFT_EYE,RIGHT_EYE
                    left,lspan=eye_aspect_ratio(sample.landmarks,LEFT_EYE)
                    right,rspan=eye_aspect_ratio(sample.landmarks,RIGHT_EYE)
                    info.update(left_ear=left,right_ear=right,eye_span_px=min(lspan,rspan))
                except (ValueError,IndexError,TypeError):pass
                geometry.append(info)
            state['landmarks']={'samples':geometry,'source_id':seq,
                                'source_age_ms':age if math.isfinite(age) else None,
                                'source_at':self.clock()-age/1000. if math.isfinite(age) else None,
                                'stale':stale,'shape':list(shape)}
        trace_reader=getattr(self.app.vision,'latest_tracking_trace_sample',None)
        if callable(trace_reader):
            _samples,age,stale,_seq,_shape,trace=trace_reader()
            state['visual_timing']=dict(trace,source_age_ms=age if math.isfinite(age) else None,
                                        stale=bool(stale))
        with self.lock:
            state['acceptance']={'owned':self.owned,'pending':self.pending,
                                 'lease_remaining_ms':max(0.,self.deadline-self.clock())*1000.}
        return {'ok':True,'state':state}

    def dispatch(self,request):
        if not isinstance(request,dict):raise ValueError('验收请求需要JSON对象')
        op=request.get('op')
        if op in ('ui_show','ui_inspect','ui_detail','ui_close_details'):
            return self._ui_dispatch(request)
        if op=='status':return self.status()
        if op=='health':
            reader=getattr(self.app,'competition_snapshot',None)
            if not callable(reader):raise ValueError('当前软件没有比赛健康检查接口')
            return {'ok':True,'health':reader()}
        if op=='evidence':
            reader=getattr(self.app.control,'evidence_snapshot',None)
            if not callable(reader):raise ValueError('当前控制服务没有证据记录器')
            return {'ok':True,'evidence':reader(limit=request.get('limit',120),
                                               after_id=request.get('after_id',0))}
        if op in ('dialog_status','dialog_submit','dialog_reset','dialog_listen','dialog_cancel'):
            dialog=getattr(self.app,'dialog',None)
            if dialog is None:raise ValueError('对话服务尚未就绪')
            if op=='dialog_status':
                audio_level=getattr(self.app,'audio_level',None)
                cache_reader=getattr(getattr(self.app,'tts',None),'cache_status',None)
                cache=cache_reader() if callable(cache_reader) else {}
                return {'ok':True,'dialog':dialog.snapshot(),'metrics':dict(dialog.client.last_metrics),
                        'history_messages':len(dialog.client.history),'jobs':dialog._jobs.unfinished_tasks,
                        'audio':audio_level() if callable(audio_level) else {},
                        'tts_busy':bool(getattr(getattr(self.app,'tts',None),'busy',False)),
                        'tts_cache':cache if isinstance(cache,dict) else {}}
            if op=='dialog_submit':
                text=request.get('text');route=request.get('route','auto')
                if not isinstance(text,str) or not text.strip() or len(text)>2000:raise ValueError('请输入2000字以内文字')
                if route not in ('auto','local','api'):raise ValueError('未知对话模式')
                if dialog._jobs.unfinished_tasks:raise ValueError('上一轮对话尚未完成')
                if not dialog.submit(text,route=route):raise ValueError('对话请求未被接受')
            elif op=='dialog_reset':dialog.reset_context()
            elif op=='dialog_cancel':dialog.cancel()
            elif op=='dialog_listen':
                enabled=request.get('enabled')
                if type(enabled) is not bool:raise ValueError('监听开关需要布尔值')
                dialog.listen(enabled)
            return {'ok':True,'dialog':dialog.snapshot()}
        if op=='stop':
            self.stop_tracking();return {'ok':True,'stopped':True}
        if op=='track_renew':
            with self.lock:
                if self.closed or not self.owned or self.clock()>=self.deadline:
                    raise ValueError('验收跟踪租约已失效，请重新开始')
                self.deadline=self.clock()+.75
            return {'ok':True}
        if op!='track_start':raise ValueError('仅支持status/track_start/track_renew/stop')
        with self.lock:
            if self.closed:raise ValueError('验收接口已关闭')
            if self.pending or self.starting or self.app.control.tracking:raise ValueError('跟踪已运行，请先停止')
            self._check_ready()
            self.generation+=1;token=self.generation
            self.deadline=self.clock()+.75;self.pending=True
        done=threading.Event();result={'ok':False,'error':'启动请求超时'}
        def start():
            claimed=False
            try:
                with self.lock:
                    if self.closed or token!=self.generation or self.clock()>=self.deadline:return
                    # Read readiness again when Tk actually executes this
                    # callback; queued work must not act on old geometry.
                    self._check_ready()
                    if self.app.control.tracking:raise ValueError('已有其他跟踪任务')
                    self.starting=True;self.pending=False;self.owned=True
                    claimed=True
                success=bool(self.app.control.start_tracking(self.app.camera,self.app.vision))
                with self.lock:
                    valid=not self.closed and token==self.generation and self.clock()<self.deadline
                    self.starting=False
                    if valid:
                        self.owned=success
                        self.owned_thread=getattr(self.app.control,'_track_thread',None) if success else None
                        if not success:self.deadline=0.
                        result.clear();result.update(ok=success)
                    else:
                        if token==self.generation:
                            self.generation+=1;self.pending=self.owned=False;self.deadline=0.
                            self.owned_thread=None
                        result.update(ok=False,error='启动租约已撤销')
                # A start that crossed stop/expiry must never leave the motor
                # enabled, even if the control call returned after watchdog.
                if success and not valid:self.app.control.stop_tracking()
            except Exception as exc:
                with self.lock:
                    self.starting=False
                    if token==self.generation:
                        self.generation+=1;self.pending=self.owned=False;self.deadline=0.
                        self.owned_thread=None
                result.update(ok=False,error=str(exc))
                if claimed:self.app.control.stop_tracking()
            finally:done.set()
        if not self.app.post(start,critical=True):
            self.stop_tracking();raise ValueError('界面正在关闭')
        if not done.wait(1.2):
            self.stop_tracking();raise ValueError('界面响应超时，已撤销启动')
        return result

    def _ui_dispatch(self,request):
        """Allowlisted UI inspection on the existing private acceptance socket.

        These operations cannot press motion, delete, edit or alarm buttons.
        All Tk access stays on its owning thread.
        """
        op=request['op'];done=threading.Event();expired=threading.Event()
        result={'ok':False,'error':'界面检查超时'}
        page=request.get('page')
        if op=='ui_show' and page not in ('home','enroll','manage','attendance','gimbal','voice','settings'):
            raise ValueError('未知界面页面')
        kind=request.get('kind');identifier=request.get('id')
        if op=='ui_detail' and (kind not in ('owner','event','stranger') or
                               not isinstance(identifier,(str,int)) or len(str(identifier))>128):
            raise ValueError('无效的只读详情请求')
        def inspect():
            if expired.is_set():done.set();return
            try:
                from app.ui.details import FaceDetailsWindow,show_face_details
                if op=='ui_show':
                    result.update(ok=bool(self.app.show_page(page)))
                elif op=='ui_detail':
                    show_face_details(self.app,kind,identifier);result.update(ok=True)
                elif op=='ui_close_details':
                    for win in self.app.root.winfo_children():
                        if isinstance(win,FaceDetailsWindow):win.close()
                    result.update(ok=True)
                else:
                    buttons=[]
                    def walk(widget):
                        if widget.winfo_class() in ('TButton','Button','TCheckbutton'):
                            buttons.append(dict(text=str(widget.cget('text')),
                                command=bool(widget.cget('command')),
                                state=str(widget.cget('state')),visible=bool(widget.winfo_ismapped()),
                                x=widget.winfo_rootx(),y=widget.winfo_rooty(),
                                width=widget.winfo_width(),height=widget.winfo_height()))
                        for child in widget.winfo_children():walk(child)
                    walk(self.app.root)
                    windows=[win for win in self.app.root.winfo_children() if isinstance(win,FaceDetailsWindow)]
                    result.update(ok=True,page=type(self.app._current).__name__,buttons=buttons,
                        details=[dict(loading=win._loading,has_photo=win._photo is not None,
                            image_count=len(win._images),status=str(win.status.cget('text')),
                            metadata_chars=len(win.metadata.get('1.0','end').strip())) for win in windows])
            except Exception as exc:result.update(ok=False,error=str(exc))
            finally:done.set()
        if not self.app.post(inspect,critical=True):raise ValueError('界面正在关闭')
        if not done.wait(1.5):expired.set()
        return result

    def stop_tracking(self):
        with self.lock:
            self.generation+=1;self.pending=self.owned=False;self.deadline=0.
            self.owned_thread=None
        self.app.control.stop_tracking()

    def _check_ready(self):
        if getattr(self.app,'_closing',False):raise ValueError('界面正在关闭')
        vision=self.app.vision.status()
        if not vision.get('ready') or vision.get('analyzer') is False:
            raise ValueError('人脸分析尚未就绪')
        frame,age=self.app.camera.latest_with_age()
        if frame is None or not math.isfinite(age) or not 0<=age<=.25:
            raise ValueError('相机画面不新鲜')
        samples,age_ms,stale,_seq,shape=self.app.vision.latest_tracking_sample()
        if (stale or not samples or len(shape)<2 or min(shape)<=0
                or not math.isfinite(age_ms) or not 0<=age_ms<=300):
            raise ValueError('需要新鲜人脸才能开始验收跟踪')
        if not self.app.control.gimbal or not self.app.control.gimbal.ready():
            raise ValueError('云台链路尚未就绪')

    def _lease_tick(self):
        with self.lock:
            expired=(self.owned or self.pending) and self.clock()>=self.deadline
            should_stop=expired and self.owned and (self.owned_thread is None or
                          getattr(self.app.control,'_track_thread',None) is self.owned_thread)
            if expired:
                self.generation+=1;self.owned=self.pending=False;self.deadline=0.
                self.owned_thread=None
        if should_stop:self.app.control.stop_tracking()
        return expired

    def _watch(self):
        while not self.stop_event.wait(.05):self._lease_tick()

    def close(self):
        with self.lock:
            if self.closed:return
            self.closed=True;should_stop=self.owned or self.pending
        if should_stop:self.stop_tracking()
        self.stop_event.set();self.server.shutdown();self.server.server_close()
        try:
            current=self.path.lstat()
            if (current.st_dev,current.st_ino)==self.socket_identity:self.path.unlink()
        except FileNotFoundError:pass


def start_acceptance(app,path):
    if not path:return None
    if os.name!='posix':raise RuntimeError('本机验收接口需要Linux Unix socket')
    return AcceptanceControl(app,path)
