"""PCA9685 direct I2C link. No C30D frames, serial probing or auto-motion."""
from __future__ import annotations

import importlib.util
import math
from pathlib import Path
import threading
import time


def load_board(path):
    path = Path(path).resolve()
    spec = importlib.util.spec_from_file_location('guard_pan_tilt_driver', path.with_name('pan_tilt.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module, module.load_config(path)


class PcaGimbalLink:
    def __init__(self, path, params, dry_run=False, enabled=True, on_error=None, bus_factory=None):
        self.module, self.board = load_board(path)
        self.params = params
        self.dry_run, self.enabled = dry_run, enabled
        self.on_error = on_error or (lambda message: None)
        self.bus_factory = bus_factory
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread = None
        self._target = [0.0, 0.0]
        self._applied = [0.0, 0.0]
        self._armed = False
        self._release = False
        self.state = 'disabled'
        self.error = ''
        self.tx_frames = 0
        self.last_tx = 0.0
        # UI coordinates are offsets from calibrated home: left positive, up positive.
        pan, tilt = self.board['pan'], self.board['tilt']
        self.limits = (
            (max(params.pan_min, pan['home_angle'] - pan['max_angle']),
             min(params.pan_max, pan['home_angle'] - pan['min_angle'])),
            (max(params.tilt_min, tilt['min_angle'] - tilt['home_angle']),
             min(params.tilt_max, tilt['max_angle'] - tilt['home_angle'])))
        if any(low >= high or not low <= 0 <= high for low, high in self.limits):
            raise ValueError('云台相对角度限制与舵机配置不兼容，必须包含回中位置 0')

    def start(self):
        if not self.enabled or self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self.state = 'connecting'
        self._thread = threading.Thread(target=self._run, name='gimbal-i2c', daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)
            if self._thread.is_alive():
                raise RuntimeError('I2C 控制线程仍未退出，请勿重新连接')

    def set_pose(self, pan, tilt, enable=True):
        values = [float(pan), float(tilt)]
        if not all(math.isfinite(value) for value in values):
            raise ValueError('云台角度必须为有限数字')
        with self._lock:
            if self.state != 'online':
                return False
            self._target = [max(low, min(high, value))
                            for value, (low, high) in zip(values, self.limits)]
            self._armed = bool(enable)
            if not enable:
                self._release = True
            return True

    def center(self):
        return self.set_pose(0, 0)

    def hold(self):
        # Stop tracking motion but retain PWM at the last commanded position.
        with self._lock:
            self._target = list(self._applied)

    def release(self):
        with self._lock:
            self._armed = False
            self._release = True
            self._target = list(self._applied)

    def pose(self):
        with self._lock:
            return dict(pan=self._target[0], tilt=self._target[1], enable=self._armed)

    def _run(self):
        bus = driver = control = handle = None
        try:
            if self.dry_run:
                class NullDriver:
                    def set_pulse(self, channel, pulse): pass
                    def disable(self, channel): pass
                driver = NullDriver()
            else:
                import fcntl
                handle = open('/dev/i2c-{}'.format(self.board['bus']), 'rb', buffering=0)
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                factory = self.bus_factory
                if factory is None:
                    try:
                        from smbus2 import SMBus
                    except ImportError:
                        from smbus import SMBus
                    factory = SMBus
                bus = factory(self.board['bus'])
                driver = self.module.PCA9685(bus, self.board['address'],
                    self.board['frequency_hz'], self.board['oscillator_hz'])
            control = self.module.PanTilt(driver, self.board)
            if not self.dry_run:
                driver.initialize()  # All channels off. No position command at startup.
            with self._lock:
                self.state = 'online'
            previous = None
            while not self._stop.wait(0.02):
                with self._lock:
                    if self._release:
                        control.release()
                        previous = None
                        self._release = False
                    if not self._armed:
                        continue
                    step = self.params.step_deg
                    self._applied = [value + max(-step, min(step, target - value))
                                     for value, target in zip(self._applied, self._target)]
                    current = tuple(self._applied)
                    if current == previous:
                        continue
                    control.angles['pan'] = self.board['pan']['home_angle'] - current[0]
                    control.angles['tilt'] = self.board['tilt']['home_angle'] + current[1]
                    control.output('pan')
                    control.output('tilt')
                    previous = current
                    self.tx_frames += 1
                    self.last_tx = time.monotonic()
        except Exception as exc:
            with self._lock:
                self.error = str(exc)
                self.state = 'error'
                self._armed = False
                self._target = list(self._applied)
            self.on_error('PCA9685 I2C 失败：{}；检查接线后手动重新连接'.format(exc))
        finally:
            if control is not None:
                try:
                    control.release()
                except Exception as exc:
                    self.error = 'PWM 关闭失败：{}；必要时使用 OE 或断开舵机电源'.format(exc)
                    self.state = 'error'
                    self.on_error(self.error)
            if bus is not None:
                bus.close()
            if handle is not None:
                handle.close()
            with self._lock:
                self._armed = False
                if self.state != 'error':
                    self.state = 'disabled'

    def snapshot(self):
        with self._lock:
            return dict(state=self.state, healthy=self.state == 'online',
                port='/dev/i2c-{} @ 0x{:02x}'.format(self.board['bus'], self.board['address']),
                tx_age=time.monotonic() - self.last_tx if self.last_tx else 999.0,
                pan=self._target[0], tilt=self._target[1], enable=self._armed,
                commanded_pan=self._applied[0], commanded_tilt=self._applied[1],
                actual_pan=None, actual_tilt=None, firmware_link=None,
                dry_run=self.dry_run, error=self.error, limits=self.limits,
                stats=dict(tx_frames=self.tx_frames, rx_frames=0,
                           tx_errors=int(bool(self.error)), reconnects=0))

    def probe(self):
        # Do not issue a movement or touch the bus from the UI thread.
        return self.snapshot()
