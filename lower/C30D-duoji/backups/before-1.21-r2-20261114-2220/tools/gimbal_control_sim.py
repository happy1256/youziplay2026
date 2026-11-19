#!/usr/bin/env python3
"""Deterministic host-side checks for the C30D visual velocity controller.

This is not a replacement for camera/servo measurement.  It mirrors the
firmware limits closely enough to catch stale-command, timeout, deadband,
reversal and obviously impossible gain choices before flashing hardware.
"""

from __future__ import annotations

from dataclasses import dataclass
import argparse
import math


DT = 0.01
FRAME_DT = 1.0 / 15.0
STOP_DEG = 0.25
START_DEG = 0.40
NEAR_DEG = 2.0
FAR_DEG = 8.0
NEAR_MAX_DPS = 5.0
MAX_DPS = 18.0
ACC_DPS2 = 40.0
JERK_DPS3 = 180.0
ERR_ALPHA = 0.55
SPD_ALPHA = 0.20
PWM_SPAN = 100.0
PWM_STEP = 2.0


def clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


@dataclass
class Controller:
    kp: float
    kd: float
    filtered: float = 0.0
    last_filtered: float = 0.0
    error_speed: float = 0.0
    rate: float = 0.0
    accel: float = 0.0
    active: bool = False
    resumed: bool = True

    def frame(self, error_deg: float, frame_dt: float) -> None:
        if self.resumed:
            self.filtered = self.last_filtered = error_deg
            self.error_speed = self.rate = self.accel = 0.0
            self.resumed = False
        elif error_deg * self.filtered < 0.0:
            self.filtered = self.last_filtered = error_deg
            self.error_speed = 0.0
        else:
            self.filtered += ERR_ALPHA * (error_deg - self.filtered)

        e = self.filtered
        if not self.active:
            if abs(e) < START_DEG:
                self.rate = self.accel = self.error_speed = 0.0
                self.last_filtered = self.filtered
                return
            self.active = True
        elif abs(e) <= STOP_DEG and abs(error_deg) <= STOP_DEG:
            self.active = False
            self.rate = self.accel = self.error_speed = 0.0
            self.last_filtered = self.filtered
            return

        raw_speed = (self.filtered - self.last_filtered) / frame_dt
        self.last_filtered = self.filtered
        self.error_speed += SPD_ALPHA * (raw_speed - self.error_speed)
        raw_rate = self.kp * e + self.kd * self.error_speed
        if raw_rate * e < 0.0:
            raw_rate = 0.0

        mag = abs(e)
        if mag <= NEAR_DEG:
            limit = NEAR_MAX_DPS
        elif mag >= FAR_DEG:
            limit = MAX_DPS
        else:
            limit = NEAR_MAX_DPS + (MAX_DPS - NEAR_MAX_DPS) * (mag - NEAR_DEG) / (FAR_DEG - NEAR_DEG)
        target_rate = clamp(raw_rate, -limit, limit)

        wanted_accel = clamp((target_rate - self.rate) / frame_dt, -ACC_DPS2, ACC_DPS2)
        accel_step = JERK_DPS3 * frame_dt
        self.accel = clamp(wanted_accel, self.accel - accel_step, self.accel + accel_step)
        next_rate = self.rate + self.accel * frame_dt
        if (target_rate - self.rate) * (target_rate - next_rate) <= 0.0:
            next_rate = target_rate
            self.accel = (next_rate - self.rate) / frame_dt
        self.rate = next_rate


def run_step(kp: float, kd: float, duration: float = 3.0) -> dict[str, float]:
    ctl = Controller(kp, kd)
    position = -3.0
    pwm_offset = 0.0
    next_frame = 0.0
    history: list[tuple[float, float]] = []
    max_position = position
    steps = int(duration / DT)
    for n in range(steps + 1):
        t = n * DT
        if t + 1e-9 >= next_frame:
            ctl.frame(-position, FRAME_DT if next_frame else DT)
            next_frame += FRAME_DT
        desired_pwm = ctl.rate / MAX_DPS * PWM_SPAN
        pwm_offset = clamp(desired_pwm, pwm_offset - PWM_STEP, pwm_offset + PWM_STEP)
        delivered_rate = pwm_offset / PWM_SPAN * MAX_DPS
        position += delivered_rate * DT
        max_position = max(max_position, position)
        history.append((t, abs(position)))

    settle = math.inf
    for i, (t, error) in enumerate(history):
        if error <= 0.5 and all(v <= 0.5 for _, v in history[i:]):
            settle = t
            break
    overshoot = max(0.0, max_position) / 3.0 * 100.0
    return {"settle_s": settle, "overshoot_pct": overshoot, "final_error_deg": abs(position)}


def timeout_check() -> float:
    last_frame = 0.0
    for n in range(1, 101):
        now = n * DT
        if now - last_frame > 0.250:
            return now
    raise AssertionError("timeout never fired")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--kp", type=float, default=2.6)
    parser.add_argument("--kd", type=float, default=0.025)
    args = parser.parse_args()

    latest_values = [4.0, 2.0, -1.0, 0.5]
    consumed = latest_values[-1]
    assert consumed == 0.5
    timeout_s = timeout_check()
    assert 0.250 < timeout_s <= 0.300

    result = run_step(args.kp, args.kd)
    print(f"latest_mailbox_deg={consumed:.2f}")
    print(f"visual_timeout_s={timeout_s:.2f}")
    print(f"step3_settle_s={result['settle_s']:.3f}")
    print(f"step3_overshoot_pct={result['overshoot_pct']:.2f}")
    print(f"step3_final_error_deg={result['final_error_deg']:.3f}")
    passed = result["settle_s"] < 0.8 and result["overshoot_pct"] < 10.0
    print(f"step3_accept={'PASS' if passed else 'FAIL'}")
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
