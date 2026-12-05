"""云台 / 语音控制服务：C30D UART3 云台与语音串口 + 人脸跟踪闭环。

界面只调这里的方法（都是非阻塞的），真正的串口读写在 links 的线程里。
跟踪闭环放在自己的线程里跑，UI 只读姿态和健康状态。
"""
from __future__ import annotations

import threading
import time
from collections import deque
from typing import Callable, Optional

from core.config import Config
from core.protocol import v4
from links.base import LinkCallbacks, LinkConfig
from app.services.voice_autoscan import discover_voice_port
from links.gimbal_serial import GimbalLink, GimbalParams
from core.protocol import c30d
from core.scheduling import set_current_thread_nice
from links.voice_v4 import VoiceLink
from app.services.acceptance_evidence import AcceptanceEvidence


class ControlService:
    def __init__(
        self,
        config: Config,
        on_log: Optional[Callable[[str], None]] = None,
        on_error: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.config = config
        self._on_log = on_log or (lambda message: None)
        # 错误统一走 app 的 on_error，避免状态栏错误计数与实际日志对不上
        self._on_error = on_error or (lambda message: None)
        self.gimbal: Optional[GimbalLink] = None
        self.voice: Optional[VoiceLink] = None
        self._track_stop = threading.Event()
        self._track_thread: Optional[threading.Thread] = None
        self._track_reaper: Optional[threading.Thread] = None
        self._track_guard = threading.RLock()
        self._track_lifecycle = threading.RLock()
        self._stop_delivered = False
        self._tracking_info = {}
        self._track_jitter_ms = deque(maxlen=300)
        self.evidence = AcceptanceEvidence()
        self._auto_start_cancelled=False
        self._pan = 0.0
        self._tilt = 0.0
        self._last_voice_rx: Optional[tuple] = None
        self._voice_scan_stop = threading.Event()
        self._voice_scan_thread: Optional[threading.Thread] = None
        # Compatibility telemetry only; weapon coordinates never drive a servo.
        self._threat_lock = threading.Lock()
        self._threat = None            # {"cx","cy","ts","class_id"}
        self._threat_timeout = 0.8     # 秒；超过则忽略刀具目标

    # ---------- 生命周期 ----------
    def start(self) -> None:
        self.start_gimbal()
        self.start_voice()
        self.start_voice_autoscan()

    # ---------- 语音模块自动发现 ----------
    def start_voice_autoscan(self) -> None:
        """后台线程：USB 语音模块插上就自动连上，不用手填端口。"""
        if self._voice_scan_thread and self._voice_scan_thread.is_alive():
            return
        self._voice_scan_stop.clear()
        self._voice_scan_thread = threading.Thread(
            target=self._voice_scan_loop, name="voice-scan", daemon=True
        )
        self._voice_scan_thread.start()

    def _voice_scan_loop(self) -> None:
        while not self._voice_scan_stop.is_set():
            if self._voice_scan_stop.wait(8.0):
                return
            serial_cfg = self.config.serial
            if not serial_cfg.voice_auto_scan:
                continue
            if self.voice is not None and getattr(self.voice, "state", "") == "online":
                continue
            try:
                port, reason = discover_voice_port(
                    serial_cfg.voice_baud, exclude=[self.gimbal.config.port] if self.gimbal else []
                )
            except Exception as exc:
                self._log("语音模块自动扫描失败：%s" % exc)
                continue
            if port:
                serial_cfg.voice_port = port
                serial_cfg.voice_enabled = True
                self.start_voice()
                self._log("已自动连接语音模块：%s（%s）" % (port, reason))
            else:
                self._log("语音模块自动扫描：%s" % reason)

    def stop_voice_autoscan(self) -> None:
        self._voice_scan_stop.set()
        if self._voice_scan_thread and self._voice_scan_thread.is_alive():
            self._voice_scan_thread.join(timeout=2.0)
        self._voice_scan_thread = None

    def start_gimbal(self) -> None:
        if self.gimbal is not None:
            return
        cfg, serial_cfg = self.config.gimbal, self.config.serial
        if not cfg.enabled or not serial_cfg.gimbal_enabled:
            return
        self.gimbal = GimbalLink(
            LinkConfig(port=serial_cfg.gimbal_port, baud=serial_cfg.gimbal_baud,
                       enabled=True, dry_run=serial_cfg.dry_run,
                       log_path=self.config.log_dir() / "frames_gimbal.db"),
            params=GimbalParams(pan_min=cfg.pan_min, pan_max=cfg.pan_max,
                                tilt_min=cfg.tilt_min, tilt_max=cfg.tilt_max,
                                heartbeat_hz=cfg.heartbeat_hz, link_timeout_ms=cfg.link_timeout_ms,
                                auto_scan=serial_cfg.gimbal_auto_scan,
                                scan_hints=serial_cfg.gimbal_scan_hints,
                                # Display/recognition retention must never
                                # widen the independent motion safety window.
                                target_timeout=min(.250,self.config.vision.detect_max_age_ms / 1000.0),
                                pan_pid=(cfg.visual_pan_kp,cfg.visual_pan_ki,cfg.visual_pan_kd),
                                 tilt_pid=(cfg.visual_tilt_kp,cfg.visual_tilt_ki,cfg.visual_tilt_kd),
                                 microstep_pulses=(cfg.micro_pan_pos_us,cfg.micro_pan_neg_us,
                                                   cfg.micro_tilt_pos_us,cfg.micro_tilt_neg_us),
                                 microstep_degrees=(cfg.microstep_deg,)*4),
            evidence=self.evidence,
            callbacks=LinkCallbacks(on_state=lambda state: self._log("C30D 串口 " + state),
                                    on_error=self._on_link_error, on_frame=self._on_gimbal_frame))
        self.gimbal.start()
        self._log("C30D UART3 链路已启动：%s @ %d，等待 0x58 协议2握手" %
                  (serial_cfg.gimbal_port, serial_cfg.gimbal_baud))

    def start_voice(self) -> None:
        serial_cfg = self.config.serial
        if self.voice is not None or not serial_cfg.voice_enabled:
            return
        self.voice = VoiceLink(
            LinkConfig(
                port=serial_cfg.voice_port,
                baud=serial_cfg.voice_baud,
                enabled=serial_cfg.voice_enabled,
                dry_run=serial_cfg.dry_run,
                log_path=self.config.log_dir() / "frames_voice.db",
            ),
            callbacks=LinkCallbacks(
                on_state=lambda state: self._log("语音链路 %s (%s)" % (state, serial_cfg.voice_port)),
                on_error=self._on_link_error,
                on_frame=self._on_voice_frame,
            ),
        )
        self.voice.start()
        self._log("语音链路已启动：%s @ %d" % (serial_cfg.voice_port, serial_cfg.voice_baud))

    def stop(self) -> None:
        self.stop_tracking()
        self.stop_voice_autoscan()
        for link in (self.gimbal, self.voice):
            if link is not None:
                try:
                    link.stop()
                except Exception:
                    pass
        self.gimbal = None
        self.voice = None

    # ---------- 云台操作 ----------
    def set_pose(self, pan: float, tilt: float, enable: bool = True) -> None:
        if self.gimbal is not None:
            self._stop_delivered=False
            self.gimbal.set_pose(pan, tilt, enable=enable)
            pose = self.gimbal.pose()
            self._pan, self._tilt = pose['pan'], pose['tilt']

    def jog(self, delta_pan: float, delta_tilt: float) -> None:
        if self.gimbal is not None:
            pose=self.gimbal.pose()
            self._pan,self._tilt=pose['pan'],pose['tilt']
        self._pan = max(self.config.gimbal.pan_min, min(self.config.gimbal.pan_max, self._pan + delta_pan))
        self._tilt = max(self.config.gimbal.tilt_min, min(self.config.gimbal.tilt_max, self._tilt + delta_tilt))
        self.set_pose(self._pan, self._tilt, enable=True)

    def center(self) -> None:
        self._pan, self._tilt = 0.0, 0.0
        if self.gimbal is not None:
            self._stop_delivered=False
            self.gimbal.center()

    def hold(self) -> None:
        if self.gimbal is not None:
            self.gimbal.hold()
            pose = self.gimbal.pose()
            self._pan, self._tilt = pose['pan'], pose['tilt']

    def release(self) -> None:
        self.stop_tracking()

    def calibration_pulse(self,axis,offset_us,duration_ms=120):
        """One bounded MCU-timed calibration pulse; never starts tracking."""
        with self._track_lifecycle:
            self.stop_tracking()
            with self._track_guard:
                if self.gimbal is None:raise ValueError('云台未连接')
                # Re-arm stop so UI STOP can cancel even before the MCU timer.
                self._stop_delivered=False
                return self.gimbal.calibration_pulse(axis,offset_us,duration_ms)

    def send_voice(self, cmd_id: int) -> bool:
        if self.voice is None:
            self._log("语音模块未启用（设置里填 voice_port 并打开 voice_enabled）")
            return False
        ok = self.voice.send_command(cmd_id)
        self._log("发送语音指令 %s (%s)" % (v4.name_of(cmd_id), "成功" if ok else "失败"))
        return ok

    # ---------- 跟踪闭环 ----------
    @property
    def tracking(self) -> bool:
        return bool(self._track_thread and self._track_thread.is_alive())

    def start_tracking(self, camera, vision) -> bool:
        with self._track_lifecycle:
            return self._start_tracking(camera, vision)

    def _start_tracking(self, camera, vision) -> bool:
        if self.tracking:
            if self._track_stop.is_set():
                self._log("上一轮跟踪线程正在退出，请稍后重新开启")
                return False
            return True
        if self.gimbal is None or not self.gimbal.ready():
            self._log("C30D 串口尚未启动，无法开始跟踪")
            return False
        self._track_stop.clear()
        self._stop_delivered=False
        resume=getattr(self.gimbal,'resume_tracking',None)
        if resume:resume()
        self._auto_start_cancelled=False
        self._track_thread = threading.Thread(
            target=self._track_loop, args=(camera, vision), name="tracking", daemon=True
        )
        self._track_thread.start()
        self._log("开始人脸跟踪（%.0fHz）" % self.config.gimbal.tracking_hz)
        return True

    def stop_tracking(self) -> None:
        requested_at=time.monotonic()
        self.evidence.record('tracking_stop_requested',at=requested_at)
        self._auto_start_cancelled=True
        # Revoke publication before waiting for anything. The serial stop bypasses
        # the normal command queue and shares the writer's pose/write lock.
        self._track_stop.set()
        with self._track_lifecycle:
            with self._track_guard:
                link=self.gimbal
                if link is not None:
                    link.tracking=False
                    if not self._stop_delivered:
                        stop=getattr(link,'stop_motion',None) or getattr(link,'release',None) or link.hold
                        self._stop_delivered=stop() is not False
                self.clear_threat()
            thread=self._track_thread
            if thread is not None and thread is not threading.current_thread():
                thread.join(timeout=.3)
            if thread is not None and thread.is_alive():
                self._tracking_info={'valid':False,'stopped':True,'stopping':True}
                if not (self._track_reaper and self._track_reaper.is_alive()):
                    self._track_reaper=threading.Thread(
                        target=self._finish_tracking_stop,args=(thread,),
                        name='tracking-reaper',daemon=True)
                    self._track_reaper.start()
            else:
                self._track_thread=None
                self._tracking_info={'valid':False,'stopped':True}
        self.evidence.record('tracking_stop_returned',stop_wire_delivered=self._stop_delivered,
            metrics={'stop_request_to_return_ms':(time.monotonic()-requested_at)*1000.})
        self._log("已停止人脸跟踪，停止帧已写入串口，机械停稳需实测" if self._stop_delivered else
                  "已撤销跟踪发布，停止帧未确认写入串口，保持下位机超时保护")

    def _finish_tracking_stop(self, thread) -> None:
        thread.join()
        with self._track_lifecycle:
            if self._track_thread is thread:
                self._track_thread=None
                self._tracking_info={'valid':False,'stopped':True}
        self._log("人脸跟踪后台线程已退出")

    def _track_send(self,link,method,*args,**kwargs):
        with self._track_guard:
            if self._track_stop.is_set():return False
            if method=='set_visual_error' and getattr(link,'motion_rearm_required',False):return False
            return getattr(link,method)(*args,**kwargs) is not False

    def _stop_from_tracking_thread(self,link,warning):
        # Never take the lifecycle/join lock here: a UI stop may already hold
        # it while joining this very thread.
        self._track_stop.set()
        with self._track_guard:
            link.tracking=False
            if not self._stop_delivered:
                stop=getattr(link,'stop_motion',None) or getattr(link,'release',None) or link.hold
                self._stop_delivered=stop() is not False
            self._tracking_info={'valid':False,'stopped':True,'warning':warning}
        self._log(warning)

    # ---------- 刀具（次要目标）仲裁 ----------
    def set_threat_target(self, cx_px: float, cy_px: float, class_id: int = -1) -> None:
        """由 safety_yolov8 在确认到刀具框时调用；坐标是**原图像素**。

        只缓存，不直接写串口：真正的 set_visual_error 仍只由跟踪线程发出，
        保证“单一写者”，避免人脸和刀具两个来源互相拉扯。
        """
        with self._threat_lock:
            self._threat = {"cx": float(cx_px), "cy": float(cy_px),
                            "ts": time.monotonic(), "class_id": int(class_id)}

    def clear_threat(self) -> None:
        with self._threat_lock:
            self._threat = None

    def _fresh_threat(self):
        with self._threat_lock:
            threat = self._threat
        if not threat:
            return None
        if time.monotonic() - threat["ts"] > self._threat_timeout:
            return None
        return threat

    def _publish_threat(self, link, threat, source_shape) -> bool:
        """Retired motion entry point: weapons are evidence/alarm targets only."""
        return False

    def _track_loop(self, camera, vision) -> None:
        set_current_thread_nice(0)
        from opi_host.vision import TrackSmoother
        from app.services.tracking import FaceTargetSelector,DivergenceGuard,CenteringError,LostTargetRecovery

        cfg = self.config.gimbal
        smoother = TrackSmoother(cfg.smoothing)
        selector = FaceTargetSelector(cfg.lost_timeout)
        divergence=DivergenceGuard()
        centering=CenteringError()
        recovery=LostTargetRecovery();search_requested=False
        last_sample = None
        updates = 0
        period = 1.0 / max(1.0, cfg.tracking_hz)
        max_age = min(.250,self.config.vision.detect_max_age_ms / 1000.0)
        link = self.gimbal
        link.tracking = True
        previous_started = None
        def recover_target(usable):
            nonlocal search_requested
            phase=recovery.update(time.monotonic(),False,usable)
            blocked=phase=='searching' and not c30d.supports_search_firmware(getattr(link,'firmware_version',''))
            want_search=phase=='searching' and not blocked
            setter=getattr(link,'set_search',None)
            if setter and (want_search or search_requested):
                self._track_send(link,'set_search',want_search)
            search_requested=bool(setter and want_search)
            note=(('当前微步固件禁止机械搜索，保持停止' if c30d.is_microstep_firmware(getattr(link,'firmware_version','')) else
                   '当前固件未确认支持机械搜索，保持停止') if blocked else
                  '等待下位机搜索回包' if want_search else
                  '丢失目标，原地等待1秒' if phase=='waiting' else
                  '搜索已超时，保持停止' if phase=='search_timeout' else '视觉不可用，保持停止')
            return dict(recovery_phase='search_unavailable' if blocked else phase,
                        search_requested=search_requested,recovery_note=note)
        try:
            while not self._track_stop.is_set():
                started = time.monotonic()
                if getattr(link,'motion_rearm_required',False):
                    self._stop_from_tracking_thread(link,'链路重连或下位机复位，本轮跟踪已撤销，请手动重新开始')
                    break
                if previous_started is not None:
                    self._track_jitter_ms.append(abs((started-previous_started)-period)*1000.)
                previous_started=started
                frame, camera_age = camera.latest_with_age()
                detections, detection_age = [], 0.0
                detected_source_at = None
                sample_id = None
                source_trace = {}
                source_shape = frame.shape[:2] if frame is not None else (0,0)
                if frame is not None and camera_age < max_age and link.ready():
                    try:
                        if getattr(vision, "analyzer_running", False):
                            trace_reader=getattr(vision,'latest_tracking_trace_sample',None)
                            sample_reader=getattr(vision,'latest_tracking_sample',None)
                            if callable(trace_reader):
                                detections,age_ms,stale,sample_id,source_shape,source_trace=trace_reader()
                            elif callable(sample_reader):
                                detections,age_ms,stale,sample_id,source_shape=sample_reader()
                            else:
                                detections, age_ms, stale = vision.latest_detections()
                            detection_age = age_ms / 1000.0
                            detected_source_at = source_trace.get('source_at') or time.monotonic()-detection_age
                            if stale:
                                detections = []
                        else:
                            # Never perform inference in the stop/join path.
                            detections=[]
                    except Exception as exc:
                        self._log("检测失败：%s" % exc)
                remaining_age = max_age - max(camera_age + time.monotonic() - started,
                                              detection_age)
                if detections and remaining_age > 0 and min(source_shape)>0:
                    if sample_id is None or sample_id!=last_sample:
                        last_sample=sample_id
                        self.evidence.record('vision_sample_for_control',
                            source_id=sample_id,source_at=detected_source_at,
                            capture_id=source_trace.get('capture_id'),
                            detection_completed_at=source_trace.get('detection_completed_at'),
                            geometry_published_at=source_trace.get('geometry_published_at'),
                            identity_completed_at=source_trace.get('identity_completed_at'),
                            identity_samples=source_trace.get('identity_samples',[]),
                            detected_faces=len(detections))
                        target=selector.choose(detections,time.monotonic(),source_shape)
                        if target is not None:
                            cx, cy = smoother.update(target)
                            height, width = source_shape
                            # Normalize against the source frame so the same target works at every resolution.
                            face_x = cx / float(width)
                            face_y = cy / float(height)
                            (ex,ey),(error_x,error_y)=centering.update(
                                FaceTargetSelector.center(target.box),(cx,cy),source_shape,cfg)
                            if search_requested:
                                self._track_send(link,'set_search',False);search_requested=False
                            recovery.update(time.monotonic(),True)
                            # A moving person can temporarily increase image error.
                            # Record this as telemetry rather than stopping tracking.
                            growing_error=divergence.update(error_x,error_y)
                            accepted=self._track_send(link,'set_visual_error',ex, ey, valid=True, confidence=100,
                                                  max_age=remaining_age,
                                                  source_at=detected_source_at,source_id=sample_id,
                                                  source_evidence=source_trace)
                            self.evidence.record('control_publish_attempt',source_id=sample_id,
                                geometry_id=getattr(target,'geometry_id',0),
                                target_box=tuple(target.box),face_center=(face_x,face_y),
                                error_px=(ex,ey),accepted=accepted)
                            updates+=1
                            self._tracking_info={'valid':accepted,'error_px':(ex,ey),
                                                 'growing_error':growing_error,
                                                 'face_center':(face_x, face_y),
                                                 'target_point':(cfg.target_x, cfg.target_y),
                                                 'tolerance':(cfg.tolerance_x, cfg.tolerance_y),
                                                 'in_deadband':not any(centering.active),
                                                 'target_box':tuple(target.box),'updates':updates}
                        else:
                            smoother=TrackSmoother(cfg.smoothing)
                            divergence.reset()
                            centering.reset()
                            self._track_send(link,'set_visual_error',0,0,valid=False)
                            self._tracking_info={'valid':False,'updates':updates,
                                                 'target_point':(cfg.target_x, cfg.target_y),
                                                 'tolerance':(cfg.tolerance_x, cfg.tolerance_y)}
                            self._tracking_info.update(recover_target(True))
                    # The writer may repeat its heartbeat, but a cached camera
                    # result never gets re-smoothed or renews its lifetime.
                    self._tracking_info=dict(self._tracking_info,age_ms=detection_age*1000.)
                else:
                    last_sample=None
                    divergence.reset()
                    centering.reset()
                    smoother = TrackSmoother(cfg.smoothing)
                    self._track_send(link,'set_visual_error',0, 0, valid=False)
                    self._tracking_info={'valid':False,'updates':updates,
                                         'target_point':(cfg.target_x, cfg.target_y),
                                         'tolerance':(cfg.tolerance_x, cfg.tolerance_y),
                                         'age_ms':detection_age*1000. if detection_age<float('inf') else None}
                    usable=(getattr(vision,'analyzer_running',False) and frame is not None and camera_age<max_age and link.ready()
                            and detection_age<max_age and min(source_shape)>0)
                    self._tracking_info.update(recover_target(usable))
                pose = link.pose()
                self._pan, self._tilt = pose["pan"], pose["tilt"]
                # A slow observer/read must still yield; no catch-up burst.
                self._track_stop.wait(max(.005, period - (time.monotonic() - started)))
        finally:
            link.tracking = False

    # ---------- 状态 ----------
    def snapshot(self) -> dict:
        gimbal = self.gimbal.snapshot() if self.gimbal is not None else None
        voice_state = self.voice.state if self.voice is not None else "disabled"
        info=dict(self._tracking_info)
        observation=(gimbal or {}).get('observation') or {}
        blocked=[]
        if self.tracking and info.get('valid') and (gimbal or {}).get('observation_fresh'):
            for name,error,axis in zip(('水平','俯仰'),info.get('error_px',(0,0)),observation.get('axes',[])):
                estimate=axis['estimated_deg']
                if axis.get('at_limit') and ((estimate>=axis['max_deg'] and error>0) or
                                           (estimate<=axis['min_deg'] and error<0)):
                    blocked.append(name)
        info['blocked_axes']=blocked
        jitter=sorted(self._track_jitter_ms)
        info['loop_jitter_p95_ms']=(jitter[min(len(jitter)-1,int(len(jitter)*.95))]
                                    if jitter else 0.)
        info['status_reason']=('、'.join(blocked)+'估算限位（非实测角度）') if blocked else ''
        return {
            "gimbal": gimbal,
            "voice": voice_state,
            "tracking": self.tracking,
            "tracking_info": info,
            "pan": self._pan,
            "tilt": self._tilt,
            "errors": 0,
            "last_voice_rx": self._last_voice_rx,
            "stop_wire_delivered":self._stop_delivered,
        }

    def evidence_snapshot(self,limit=120,after_id=0):
        return self.evidence.snapshot(limit=limit,after_id=after_id)

    # ---------- 内部 ----------
    def _log(self, message: str) -> None:
        try:
            self._on_log(message)
        except Exception:
            pass

    def _on_link_error(self, message: str) -> None:
        self._on_error("链路错误：" + message)

    def _on_gimbal_frame(self, frame) -> None:
        # 状态帧 10Hz，不能逐帧刷日志，否则界面日志会把事件冲掉
        pass

    def _on_voice_frame(self, payload) -> None:
        cmd_id, raw = payload
        self._last_voice_rx = (cmd_id, v4.name_of(cmd_id))
        self._log("语音回传 %s" % v4.name_of(cmd_id))
