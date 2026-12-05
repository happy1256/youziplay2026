"""C30D UART3 link: one writer, binary v2 handshake, heartbeat and fresh visual errors."""
from __future__ import annotations

import math
import os
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, Optional

from core.protocol import c30d
from .base import BaseLink, LinkCallbacks, LinkConfig, LinkStats, Transport, default_transport_factory
from .port_scan import discover_serial_port
from .telemetry import FrameMirror


@dataclass
class GimbalParams:
    pan_min: float = c30d.PAN_MIN_DEG
    pan_max: float = c30d.PAN_MAX_DEG
    tilt_min: float = c30d.TILT_MIN_DEG
    tilt_max: float = c30d.TILT_MAX_DEG
    heartbeat_hz: float = 10.0
    link_timeout_ms: int = 300
    center_burst: int = 3
    auto_scan: bool = True
    scan_hints: str = "1a86,CH34,CH343,ttyACM,STM32,USART"
    handshake_timeout: float = 1.0
    handshake_retries: int = 3
    target_timeout: float = 0.3
    feedback_timeout: float = 0.6
    pan_pid: Optional[tuple] = None
    tilt_pid: Optional[tuple] = None
    # v1.22 slots: pan+, pan-, tilt+, tilt-.  Zero keeps that direction locked.
    microstep_pulses: tuple = (0, 0, 0, 0)
    microstep_degrees: tuple = (0.40, 0.40, 0.40, 0.40)


class GimbalLink(BaseLink):
    def __init__(self, config: LinkConfig, params: Optional[GimbalParams] = None,
                 callbacks: Optional[LinkCallbacks] = None,
                 transport_factory: Callable[[str, int], Transport] = default_transport_factory,
                 clock: Callable[[], float] = time.monotonic, evidence=None) -> None:
        super().__init__(config=config, callbacks=callbacks or LinkCallbacks(),
                         transport_factory=transport_factory, stats=LinkStats())
        self.params = params or GimbalParams()
        if 1.0 / self.params.heartbeat_hz >= self.params.link_timeout_ms / 2000.0:
            raise ValueError("心跳间隔必须小于下位机链路超时的一半")
        self._clock = clock
        self._evidence = evidence
        self._visual_published_at = None
        self._visual_context = {}
        self._visual_slot_replacements = 0
        self._motion_authority_used = False
        self._motion_rearm_required = False
        self._motion_rearm_reason = ''
        self._stop_observation = None
        self._framer = c30d.UplinkAssembler()
        self._lock_pose = threading.RLock()
        self._pan = self._tilt = 0.0
        self._enable = False
        self._visual = False
        self._error_x = self._error_y = 0.0
        self._confidence = 100
        self._visual_valid = False
        self._target_until = 0.0
        self._visual_source_id = None
        self._visual_source_at = None
        self._dirty = True
        self._center_remaining = 0
        self._next_tx = 0.0
        self._period = 1.0 / self.params.heartbeat_hz
        self.last_status = self.last_stats_frame = self.last_error = self.last_debug = None
        self.last_observation = None
        self._observation_at = 0.0
        self._status_at = 0.0
        self._hello_ack_at = 0.0
        self.hello = None
        self.handshake_state = "idle"
        self.firmware_version = self.protocol_version = ""
        self.capabilities = 0
        self.uplink_mode = "binary-v2"
        self._hello_at = 0.0
        self._hello_tries = 0
        self._probe_requested = False
        self._raw_bytes = bytearray()
        self.port_note = ""
        self.tracking = False
        self.reset_count = 0
        self._commands=deque()
        self._search=False
        self._search_renew_at=0.0
        self._motion_stopped=False
        self._stop_sent=False
        self._microstep_sent_mask=0
        self._telemetry = (FrameMirror(Path('/dev/shm') / ('guard-c30d-pwm-%d.json' % getattr(os,'getuid',lambda:0)()))
                           if self.config.log_path is not None and not self.config.dry_run else None)

    def supports_visual_controls(self) -> bool:
        return c30d.firmware_at_least(self.firmware_version,1,12)

    def _note(self, kind, **fields):
        if self._evidence is not None:
            try:self._evidence.record(kind, at=self._clock(), **fields)
            except Exception:pass  # Diagnostics must never interrupt control.

    @property
    def motion_rearm_required(self):
        return self._motion_rearm_required

    @staticmethod
    def _command_key(command):
        # Wire keys: PID=(command,axis,parameter), microstep=(command,slot),
        # search=(command). Configuration never queues historical values.
        if command[1] == c30d.CMD_VIS_PID:
            return command[:6]
        if command[1] == c30d.CMD_MICROSTEP_CONFIG:
            return command[:4]
        return command[:2]

    def _queue_latest_command(self, command):
        key=self._command_key(command)
        self._commands=deque(item for item in self._commands if self._command_key(item)!=key)
        self._commands.append(command)

    def _grant_motion(self):
        self._motion_authority_used=True
        self._motion_rearm_required=False
        self._motion_rearm_reason=''
        # A new deliberate action invalidates any previous stop observation.
        self._stop_observation=None

    def _revoke_motion(self, reason):
        if not self._motion_authority_used:
            return
        self._motion_rearm_required=True
        self._motion_rearm_reason=reason
        self.stop_motion()
        self._note('motion_authority_revoked', reason=reason)

    def supports_microstep_controls(self) -> bool:
        return c30d.is_microstep_firmware(self.firmware_version)

    def queue_microstep_config(self) -> None:
        pulses=tuple(self.params.microstep_pulses)
        degrees=tuple(self.params.microstep_degrees)
        if len(pulses)!=4 or len(degrees)!=4:
            raise ValueError('微步配置必须恰好包含四个方向')
        with self._lock_pose:
            self._microstep_sent_mask=0
            for slot,(pulse,step) in enumerate(zip(pulses,degrees)):
                self._queue_latest_command(c30d.build_microstep_config_frame(slot,pulse,step))

    def set_visual_pid(self, axis: int, kp: float, ki: float, kd: float) -> None:
        if axis not in (0,1) or any(not math.isfinite(v) or not 0<=v<=bound
                                    for v,bound in zip((kp,ki,kd),(5.,1.,1.))):
            raise ValueError('视觉PID: P为0～5，I/D为0～1')
        with self._lock_pose:
            if axis==0:self.params.pan_pid=(kp,ki,kd)
            else:self.params.tilt_pid=(kp,ki,kd)
            for parameter,value in enumerate((kp,ki,kd)):
                self._queue_latest_command(c30d.build_cmd_frame(c30d.CMD_VIS_PID,axis,parameter,round(value*1000)))

    def calibration_pulse(self,axis,offset_us,duration_ms=120):
        if axis not in (0,1) or not -20<=offset_us<=20 or not 20<=duration_ms<=150:
            raise ValueError('校准仅允许轴0/1、±20us、20～150ms')
        if any(not math.isfinite(float(v)) or int(v)!=v for v in (axis,offset_us,duration_ms)):
            raise ValueError('校准参数必须为整数')
        supported=c30d.firmware_at_least(self.firmware_version,1,20)
        with self._lock_pose:
            if not supported or not self.ready() or not self._motion_stopped:
                raise ValueError('校准需要1.20固件、在线链路和停止跟踪状态')
            self._stop_sent=False
            self._grant_motion()
            return self._write(c30d.build_cmd_frame(c30d.CMD_CALIBRATION_PULSE,
                axis,int(offset_us),int(duration_ms)),code=c30d.CMD_FRAME_HEAD)

    def set_search(self, enabled: bool) -> None:
        with self._lock_pose:
            if enabled and not c30d.supports_search_firmware(self.firmware_version):return
            if self._motion_stopped:return
            now=self._clock()
            if bool(enabled)==self._search and (not enabled or now<self._search_renew_at):return
            self._search=bool(enabled)
            self._search_renew_at=now+2.
            self._queue_latest_command(c30d.build_cmd_frame(c30d.CMD_SEARCH,int(enabled)))
            if enabled:
                self._grant_motion()
                if not self._visual:
                    self._visual=True;self._visual_valid=False;self._enable=False
                self._dirty=True

    def resolve_port(self) -> str:
        if not self.params.auto_scan:
            return self.config.port
        port, note = discover_serial_port(self.config.port, hints=self.params.scan_hints,
                                         last_good=getattr(self, "_last_good_port", None))
        self.port_note = note or ""
        return port

    def ready(self) -> bool:
        return bool(self.connected() and self.handshake_state == "ok"
                    and self.last_status is not None
                    and self._clock() - self._status_at <= self.params.feedback_timeout
                    and self.last_status.link_online and not self.last_status.home_active)

    def set_pose(self, pan: float, tilt: float, enable: bool = True) -> None:
        self.set_search(False)
        if not math.isfinite(pan) or not math.isfinite(tilt):
            raise ValueError("角度必须为有限数字")
        pan, tilt = c30d.clamp_angles(pan, tilt, (self.params.pan_min, self.params.pan_max),
                                     (self.params.tilt_min, self.params.tilt_max))
        with self._lock_pose:
            if enable:self._grant_motion()
            self._motion_stopped=False
            self._stop_sent=False
            self._pan, self._tilt, self._enable = pan, tilt, enable
            self._visual = self._visual_valid = False
            self._center_remaining = 0
            self._dirty = True

    def set_visual_error(self, err_x: float, err_y: float, valid: bool = True,
                         confidence: int = 100, max_age: Optional[float] = None,
                         source_at: Optional[float] = None, source_id=None,
                         source_evidence=None) -> bool:
        """Replace the visual slot once per exposure, retaining its source deadline.

        Serial heartbeats must not re-authorize the MCU's frame-gated microstep
        or renew its visual watchdog using a cached exposure.
        """
        if not math.isfinite(err_x) or not math.isfinite(err_y):
            valid, err_x, err_y = False, 0.0, 0.0
        with self._lock_pose:
            if self._motion_stopped or self._motion_rearm_required:return False
            now = self._clock()
            if valid and source_at is not None:
                if not math.isfinite(source_at) or source_at > now + 0.001:
                    valid = False
                elif self._visual_source_at is not None and source_at <= self._visual_source_at:
                    return False
            if valid and source_id is not None and source_id == self._visual_source_id:
                return False
            if self._visual and self._visual_valid and self._dirty:
                self._visual_slot_replacements+=1
            self._visual = True
            self._visual_valid = bool(valid)
            self._visual_published_at=now
            self._visual_context=dict(source_evidence or {})
            self._error_x, self._error_y = err_x, err_y
            self._confidence = max(0, min(100, int(confidence)))
            ttl = self.params.target_timeout if max_age is None else max(0.0, max_age)
            self._target_until = now + min(ttl, self.params.target_timeout)
            if source_at is not None and math.isfinite(source_at):
                self._target_until = min(self._target_until, source_at + self.params.target_timeout)
            if valid:
                self._motion_authority_used=True
                self._visual_source_id = source_id
                self._visual_source_at = source_at
                if now >= self._target_until:
                    self._visual_valid = False
            self._enable = bool(valid)
            if not self._visual_valid:self._enable=False
            self._center_remaining = 0
            self._dirty = True
            self._note('visual_slot_updated', source_id=source_id, source_at=source_at,
                       valid=bool(self._visual_valid), error_px=(err_x,err_y),
                       expires_at=self._target_until,
                       metrics={'capture_to_publish_ms':max(0.,now-source_at)*1000.}
                               if self._visual_valid and source_at is not None and math.isfinite(source_at) else {})
            return True

    def jog(self, delta_pan: float, delta_tilt: float) -> None:
        pose = self.pose()
        self.set_pose(pose["pan"] + delta_pan, pose["tilt"] + delta_tilt)

    def center(self) -> None:
        self.set_search(False)
        with self._lock_pose:
            self._grant_motion()
            self._motion_stopped=False
            self._stop_sent=False
            self._visual = self._visual_valid = False
            self._enable = True
            self._pan = self._tilt = 0.0
            self._center_remaining = max(1, self.params.center_burst)
            self._dirty = True

    def hold(self) -> None:
        self.set_search(False)
        with self._lock_pose:
            if self.last_status is not None:
                self._pan, self._tilt = self.last_status.pan_deg, self.last_status.tilt_deg
            self._visual_valid = self._enable = False
            self._center_remaining = 0
            self._dirty = True

    def release(self) -> None:
        self.stop_motion()

    def resume_tracking(self) -> None:
        with self._lock_pose:
            self._grant_motion()
            self._motion_stopped=False
            self._stop_sent=False
            self.tracking=True
            self._visual_source_id = self._visual_source_at = None
            # STOP may have discarded a partially transmitted configuration.
            # Rebuild only the latest values; no old enable/search is replayed.
            self._commands.clear()
            if self.supports_visual_controls():
                for axis,gains in enumerate((self.params.pan_pid,self.params.tilt_pid)):
                    if gains is not None:self.set_visual_pid(axis,*gains)
            if self.supports_microstep_controls():self.queue_microstep_config()

    def stop_motion(self) -> bool:
        """Synchronous, idempotent disable; no queued enable can follow it."""
        requested_at=self._clock()
        with self._lock_pose:
            self.tracking=False
            self._motion_stopped=True
            self._commands.clear()
            self._search=False
            self._visual=self._visual_valid=self._enable=False
            self._center_remaining=0
            self._target_until=0.
            self._visual_source_id = self._visual_source_at = None
            self._dirty=False
            self._next_tx=self._clock()+self._period
            if self._stop_sent:return True
            request_id=None
            if self._evidence is not None:
                request_id=self._evidence.record('link_stop_requested',at=requested_at)
            self._stop_observation={'request_id':request_id,'requested_at':requested_at,
                'wire_completed_at':None,'neutral_status_observed_at':None,
                'mechanical_stop_at':None,'ack_kind':'periodic_status_not_command_ack'}
            self._stop_sent=self._write(c30d.build_hold_frame(0,0),code=c30d.FRAME_HEAD)
            finished_at=self._clock()
            if self._stop_sent:self._stop_observation['wire_completed_at']=finished_at
            self._note('stop_wire_completed' if self._stop_sent else 'stop_wire_failed',
                request_id=request_id, requested_at=requested_at,
                metrics={'stop_request_to_wire_ms':max(0.,finished_at-requested_at)*1000.}
                        if self._stop_sent else {})
            return self._stop_sent

    def _write(self, payload: bytes, code: int = -1) -> bool:
        if self._evidence is None:
            return super()._write(payload, code)
        started=self._clock()
        success=super()._write(payload,code)
        completed=self._clock()
        if payload and payload[0]==c30d.ERR_FRAME_HEAD:
            source_at=self._visual_source_at
            published_at=self._visual_published_at
            detected_at=self._visual_context.get('detection_completed_at')
            metrics={'serial_write_ms':max(0.,completed-started)*1000.}
            valid=bool(len(payload)>5 and payload[5]&1)
            if success and valid:
                for name,value in (('capture_to_wire_ms',source_at),
                                   ('publish_to_wire_ms',published_at),
                                   ('detection_to_wire_ms',detected_at)):
                    if isinstance(value,(float,int)) and math.isfinite(value) and value<=completed:
                        metrics[name]=(completed-value)*1000.
            self._note('visual_wire_completed' if success else 'visual_wire_failed',
                source_id=self._visual_source_id,source_at=source_at,
                capture_id=self._visual_context.get('capture_id'),
                detection_completed_at=detected_at,control_published_at=published_at,
                write_started_at=started,write_completed_at=completed,
                valid=valid,metrics=metrics)
        return success

    def pose(self) -> Dict[str, float]:
        with self._lock_pose:
            pan, tilt = self._pan, self._tilt
            if (self._visual or not self._enable) and self.last_status is not None:
                pan, tilt = self.last_status.pan_deg, self.last_status.tilt_deg
            return {"pan": pan, "tilt": tilt, "enable": self._enable}

    def stop(self) -> None:
        self._stop.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        # Worker has finished: the same port is never written concurrently.
        if not (self._thread and self._thread.is_alive()) and self.connected():
            if self.supports_visual_controls():
                self._write(c30d.build_cmd_frame(c30d.CMD_SEARCH,0),code=c30d.CMD_FRAME_HEAD)
            self._write(c30d.build_error_frame(0, 0, valid=False), code=c30d.ERR_FRAME_HEAD)
        super().stop()
        if self._telemetry is not None:self._telemetry.close()
        self.handshake_state = "idle"

    def on_connected(self) -> None:
        if self._telemetry is not None:
            self._telemetry.reset()
            self._telemetry.flush(self.config.port, force=True)
        with self._lock_pose:
            self._stop_sent=False
            self._revoke_motion('serial_reconnected')
            self._commands.clear();self._search=False
        self._framer.reset()
        self._last_good_port = self.config.port
        self.last_status = self.last_stats_frame = self.last_error = self.last_debug = None
        self.last_observation = None
        self._observation_at = 0.0
        self._status_at = 0.0
        self._hello_ack_at = 0.0
        self.hello = None
        self.capabilities = 0
        self._microstep_sent_mask=0
        self._visual_source_id = self._visual_source_at = None
        self.firmware_version = self.protocol_version = ""
        self.handshake_state = "sent"
        self._hello_tries = 0
        self._raw_bytes.clear()
        self.hold()  # Never replay a pre-disconnect motion command.
        self._next_tx = 0.0
        self._send_hello()

    def _send_hello(self) -> None:
        self._hello_at = self._clock()
        self._hello_tries += 1
        self._write(c30d.build_hello_frame(), code=c30d.CMD_FRAME_HEAD)

    def _check_handshake(self, now: float) -> None:
        if self._probe_requested:
            self._probe_requested = False
            self.handshake_state = "sent"
            self._hello_tries = 0
            self._send_hello()
        if self.handshake_state == "ok":
            if now - max(self._status_at, self._hello_ack_at) > self.params.feedback_timeout:
                self._revoke_motion('feedback_timeout')
                self.hold()
                self.handshake_state = "sent"
                self._hello_tries = 0
                self._send_hello()
            return
        if now - self._hello_at < self.params.handshake_timeout:
            return
        if self._hello_tries >= self.params.handshake_retries:
            if self.handshake_state != "timeout":
                self.callbacks.on_error("UART3 握手超时：未收到兼容的 0x58 回包，运动指令已暂停")
            self.handshake_state = "timeout"
        self._send_hello()

    def _expire_visual_target(self, now: float) -> None:
        # Caller owns _lock_pose. Marking dirty schedules one immediate invalid
        # AB; subsequent heartbeats remain HELLO without extending visual life.
        if self._visual and self._visual_valid and now >= self._target_until:
            self._note('visual_source_expired',source_id=self._visual_source_id,
                       source_at=self._visual_source_at,deadline=self._target_until)
            self._visual_valid = self._enable = False
            self._dirty = True

    def io_cycle(self) -> None:
        now = self._clock()
        transport = self._transport
        if transport is None:
            return
        self._check_handshake(now)
        with self._lock_pose:
            # Enforce the exposure deadline at the IO cadence, independently
            # of the slower heartbeat cadence or a blocked Tk/analysis worker.
            self._expire_visual_target(self._clock())
            if self._motion_stopped and now>=self._next_tx:
                # Keep the link ready for a deliberate restart without sending
                # another disable, visual frame, search command or enabled pose.
                self._write(c30d.build_hello_frame(),code=c30d.CMD_FRAME_HEAD)
                self._next_tx=now+self._period
            if not self._motion_stopped and self.ready() and self._commands and self.supports_visual_controls():
                command=self._commands.popleft()
                sent=self._write(command,code=c30d.CMD_FRAME_HEAD)
                if sent and len(command)==c30d.CMD_FRAME_LEN and command[1]==c30d.CMD_MICROSTEP_CONFIG:
                    slot=int.from_bytes(command[2:4],'big',signed=True)
                    if 0<=slot<=3:self._microstep_sent_mask|=1<<slot
            # A configuration write can consume its serial write timeout.
            # Recheck the capture deadline immediately before selecting AB.
            now = self._clock()
            self._expire_visual_target(now)
            if not self._motion_stopped and (self._dirty or now >= self._next_tx or self._center_remaining):
                configured = (not self._commands and
                    (not self.supports_microstep_controls() or self._microstep_sent_mask == 0x0F))
                # Keep the newest unsent error in its single slot while PID /
                # direction setup is in flight; never transmit an enabled AB
                # until all current setup values have been written.
                setup_blocked = self._visual and self._visual_valid and not configured
                if setup_blocked and self.ready():
                    if now >= self._next_tx:
                        self._write(c30d.build_hello_frame(),code=c30d.CMD_FRAME_HEAD)
                        self._next_tx = now + self._period
                else:
                    pending = self._dirty
                    if not self.ready():
                        payload = c30d.build_hold_frame(0, 0)
                    elif self._center_remaining:
                        payload = c30d.build_center_frame()
                        self._center_remaining -= 1
                    elif self._visual and pending:
                        payload = c30d.build_error_frame(self._error_x, self._error_y,
                            valid=self._visual_valid, confidence=self._confidence)
                    elif self._visual:
                        payload = c30d.build_hello_frame()
                    else:
                        payload = c30d.build_frame(self._pan, self._tilt, enable=self._enable)
                    self._dirty = False
                    self._next_tx = now + self._period
                    self._write(payload, code=payload[0])
        data = transport.read(256)
        # Timestamp receipt after the blocking read, not before configuration
        # writes/read timeouts. This is software receipt, not MCU sample time.
        now = self._clock()
        if not data:
            if self._telemetry is not None: self._telemetry.flush(self.config.port)
            return
        self._raw_bytes.extend(data)
        del self._raw_bytes[:-4096]
        before = self._framer.checksum_errors
        events = self._framer.feed(data)
        self.stats.rx_errors += self._framer.checksum_errors - before
        for event in events:
            self.stats.rx_frames += 1
            self.stats.last_rx = time.monotonic()
            raw = getattr(event, "raw", b"")
            if self._telemetry is not None and isinstance(raw, bytes) and raw:
                self._telemetry.add(raw)
            if self.frame_log is not None and isinstance(raw, bytes) and raw:
                self.frame_log.add("RX", raw[0], raw)
            if isinstance(event, c30d.HelloInfo):
                if not event.raw:  # ASCII is not a protocol-v2 acknowledgement.
                    continue
                self.hello = event
                self._hello_ack_at = now
                self.firmware_version, self.protocol_version = event.version, event.protocol
                self.capabilities = event.capabilities
                previous=self.handshake_state
                self.handshake_state = ("ok" if event.protocol == "2" and
                                        event.capabilities & c30d.CAP_ERRF_FRAME else "incompatible")
                if self.handshake_state != "ok":
                    self.callbacks.on_error("C30D 协议/能力不兼容：需要协议2和0xAB视觉误差能力")
                elif previous!='ok' and self.supports_visual_controls():
                    for axis,gains in enumerate((self.params.pan_pid,self.params.tilt_pid)):
                        if gains is not None:self.set_visual_pid(axis,*gains)
                    if self.supports_microstep_controls():self.queue_microstep_config()
            elif isinstance(event, c30d.StatusFrame):
                self.last_status = event
                self._status_at = now
                stop=self._stop_observation
                if (stop and stop['wire_completed_at'] is not None
                        and stop['neutral_status_observed_at'] is None
                        and now>=stop['wire_completed_at']
                        and not event.tracking and event.pan_us==1500 and event.tilt_us==1500):
                    stop['neutral_status_observed_at']=now
                    self._note('stop_feedback_observed',request_id=stop['request_id'],
                        status_seq=event.seq,pan_us=event.pan_us,tilt_us=event.tilt_us,
                        feedback_kind='periodic_status_not_command_ack',
                        metrics={'stop_wire_to_neutral_status_ms':(now-stop['wire_completed_at'])*1000.})
                if self.handshake_state == 'ok' and not event.status & c30d.STATUS_HANDSHAKED:
                    # A fresh MCU boot revokes all pre-reset commands even when
                    # serial stays open and the 600ms feedback timer has not expired.
                    with self._lock_pose:
                        self._revoke_motion('mcu_reset')
                        self._commands.clear();self._search=False
                        self._pan,self._tilt=event.pan_deg,event.tilt_deg
                        self.hold()
                    self.last_observation=None
                    self._observation_at=0.0
                    self.reset_count+=1
                    self.handshake_state='sent'
                    self._hello_tries=0
                    self._send_hello()
            elif isinstance(event, c30d.StatsFrame):
                self.last_stats_frame = event
            elif isinstance(event, c30d.ServoObservation):
                self.last_observation = event
                self._observation_at = now
            elif isinstance(event, c30d.ErrorFrame):
                self.last_error = event
                self.callbacks.on_error("C30D 接收错误：XOR=%d 长度/超时=%d UART=%d" %
                                        (event.xor_errors, event.length_errors, event.uart_errors))
            elif isinstance(event, c30d.DebugFrame):
                self.last_debug = event
            self.callbacks.on_frame(event)
        if self._telemetry is not None: self._telemetry.flush(self.config.port)

    def recent_raw(self, limit: int = 512) -> bytes:
        return bytes(self._raw_bytes[-limit:])

    def probe(self) -> dict:
        self._probe_requested = True  # Written by io_cycle, never by the UI thread.
        raw = self.recent_raw(256)
        return {"port": self.config.port, "handshake": self.handshake_state,
                "firmware": self.firmware_version, "protocol": self.protocol_version,
                "rx_frames": self.stats.rx_frames, "raw_len": len(self._raw_bytes),
                "raw_hex": raw.hex(" ").upper(), "raw_text": raw.decode("ascii", "replace"),
                "capabilities": self.capabilities}

    def capability_names(self):
        return c30d.capability_names(self.capabilities)

    def poll_interval(self) -> float:
        return 0.004

    def snapshot(self) -> dict:
        pose = self.pose()
        status = self.last_status
        battery = status.battery_mv if status else (self.hello.battery_mv if self.hello else None)
        observation = self.last_observation
        age = max(0.0, self._clock()-self._observation_at) if observation else None
        return {"state": self.state, "port": self.config.port, "tx_age": self.tx_age(),
                "rx_age": self.rx_age(), "healthy": self.ready(), "dry_run": self.config.dry_run,
                "firmware_link": status.link_online if status else None,
                "tracking": self.tracking, **pose,
                "actual_pan": status.pan_deg if status else None,
                "actual_tilt": status.tilt_deg if status else None,
                "pan_us": status.pan_us if status else None,
                "tilt_us": status.tilt_us if status else None,
                "estimated_pan": status.pan_deg if status else None,
                "estimated_tilt": status.tilt_deg if status else None,
                "observation": observation.as_dict() if observation else None,
                "observation_age": age,
                "observation_fresh": bool(observation and age <= 0.8 and self.connected()
                                          and self.handshake_state == 'ok'
                                          and self._clock()-self._status_at <= self.params.feedback_timeout),
                "home_active": status.home_active if status else False,
                "reset_count": self.reset_count,
                 "microstep_configured": self._microstep_sent_mask==0x0F,
                 "microstep_sent_mask": self._microstep_sent_mask,
                 "microstep_pulses": tuple(self.params.microstep_pulses),
                 "microstep_degrees": tuple(self.params.microstep_degrees),
                "visual_source_id": self._visual_source_id,
                "visual_source_age_ms": (max(0.,self._clock()-self._visual_source_at)*1000.
                    if self._visual_source_at is not None else None),
                "visual_remaining_ms": max(0.,self._target_until-self._clock())*1000.,
                "visual_pending": bool(self._visual and self._visual_valid and self._dirty),
                "visual_slot_capacity": 1,
                "visual_slot_replacements":self._visual_slot_replacements,
                "configuration_commands_pending":len(self._commands),
                "motion_rearm_required":self._motion_rearm_required,
                "motion_rearm_reason":self._motion_rearm_reason,
                "stop_observation":dict(self._stop_observation) if self._stop_observation else None,
                "search_active": bool(observation and observation.flags & 0x80),
                "battery_mv": battery, "open_loop": status.open_loop if status else True,
                "stats": self.stats.as_dict(), "handshake_state": self.handshake_state,
                "firmware_version": self.firmware_version, "protocol_version": self.protocol_version,
                "capabilities": self.capabilities, "capability_names": self.capability_names(),
                "uplink_mode": self.uplink_mode, "port_note": self.port_note,
                "error": "" if self.handshake_state == "ok" else "等待 UART3 协议2握手和状态回包",
                "debug_line": self.last_debug.raw if self.last_debug else None}
