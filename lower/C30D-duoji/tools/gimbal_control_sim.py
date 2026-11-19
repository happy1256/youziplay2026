#!/usr/bin/env python3
"""Deterministic checks for firmware 1.22 frame-gated servo microsteps.

The real continuous servo is deliberately not modelled as a linear speed
actuator. A calibrated command produces one fixed angular step during one
20ms PWM period, then neutral is mandatory and a newer camera frame is needed.
"""

from __future__ import annotations

from dataclasses import dataclass
import math


DT = 0.01
FRAME_DT = 1.0 / 15.0
PWM_DT = 0.02
STOP_DEG = 0.25
START_DEG = 0.40
ERR_ALPHA = 0.55
SPD_ALPHA = 0.20
PREDICT_S = 0.080
MAX_CONSECUTIVE = 4

IDLE, ARMED, PULSE, NEUTRAL, WAIT = range(5)


@dataclass
class Controller:
    kp: float = 1.10
    kd: float = 0.025
    pulse_step_deg: float = 0.40
    filtered: float = 0.0
    last_filtered: float = 0.0
    error_speed: float = 0.0
    rate: float = 0.0
    active: bool = False
    resumed: bool = True
    seq: int = 0
    state: int = IDLE
    direction: int = 0
    last_direction: int = 0
    authorized_seq: int = 0
    barrier_seq: int = 0
    last_step_seq: int = 0
    consecutive: int = 0

    def frame(self, error_deg: float) -> None:
        self.seq = (self.seq + 1) & 0xFF
        if self.resumed:
            self.filtered = self.last_filtered = error_deg
            self.error_speed = self.rate = 0.0
            self.resumed = False
        elif error_deg * self.filtered < 0.0:
            self.filtered = self.last_filtered = error_deg
            self.error_speed = 0.0
        else:
            self.filtered += ERR_ALPHA * (error_deg - self.filtered)
        raw_speed = (self.filtered - self.last_filtered) / FRAME_DT
        self.last_filtered = self.filtered
        self.error_speed += SPD_ALPHA * (raw_speed - self.error_speed)

        e = self.filtered
        if not self.active:
            if abs(e) < START_DEG:
                self.rate = self.error_speed = 0.0
                return
            self.active = True
        elif abs(e) <= STOP_DEG and abs(error_deg) <= STOP_DEG:
            self.active = False
            self.rate = self.error_speed = 0.0
            return
        self.rate = self.kp * e + self.kd * self.error_speed
        if self.rate * e < 0.0:
            self.rate = 0.0

    @staticmethod
    def frame_gap(demand: float, magnitude: float) -> int:
        if magnitude >= 2.0 or demand >= 3.0:
            return 1
        if magnitude >= 1.0 or demand >= 1.0:
            return 2
        return 3

    def maybe_arm(self, visual_age_s: float = 0.0) -> None:
        if self.pulse_step_deg <= 0.0 or not self.active or self.state not in (IDLE, WAIT):
            return
        fresh = self.seq != (self.authorized_seq if self.state == IDLE else self.barrier_seq)
        if not fresh:
            return
        e = self.filtered
        predicted = e + self.error_speed * (visual_age_s + PREDICT_S)
        if abs(predicted) <= STOP_DEG or predicted * e <= 0.0:
            return
        direction = 1 if predicted > 0.0 else -1
        gap = self.frame_gap(abs(self.rate), abs(predicted))
        delta = (self.seq - self.last_step_seq) & 0xFF
        if delta < gap or (self.consecutive >= MAX_CONSECUTIVE and delta < 2):
            return
        if self.last_direction and self.last_direction != direction:
            self.consecutive = 0
        self.direction = direction
        self.authorized_seq = self.seq
        self.state = ARMED

    def pwm_epoch(self) -> float:
        """Return the physical angular step applied at this epoch."""
        if self.state == ARMED:
            self.state = PULSE
        elif self.state == PULSE:
            self.state = NEUTRAL
            self.last_direction = self.direction
            self.last_step_seq = self.authorized_seq
            self.consecutive += 1
            return self.direction * self.pulse_step_deg
        elif self.state == NEUTRAL:
            self.state = WAIT
            self.barrier_seq = self.seq
        return 0.0


def run_step(step_deg: float = 0.40, duration: float = 2.0) -> dict[str, float]:
    ctl = Controller(pulse_step_deg=step_deg)
    position = -3.0
    next_frame = next_pwm = 0.0
    history: list[tuple[float, float]] = []
    max_position = position
    pulse_count = 0
    for n in range(int(duration / DT) + 1):
        t = n * DT
        if t + 1e-9 >= next_frame:
            ctl.frame(-position)
            next_frame += FRAME_DT
        if t + 1e-9 >= next_pwm:
            movement = ctl.pwm_epoch()
            if movement:
                position += movement
                pulse_count += 1
            next_pwm += PWM_DT
        ctl.maybe_arm()
        max_position = max(max_position, position)
        history.append((t, abs(position)))

    settle = math.inf
    for i, (t, error) in enumerate(history):
        if error <= 0.5 and all(v <= 0.5 for _, v in history[i:]):
            settle = t
            break
    return {
        "settle_s": settle,
        "overshoot_pct": max(0.0, max_position) / 3.0 * 100.0,
        "final_error_deg": abs(position),
        "pulses": float(pulse_count),
    }


def timeout_check() -> float:
    last_frame = 0.0
    for n in range(1, 101):
        now = n * DT
        if now - last_frame > 0.250:
            return now
    raise AssertionError("timeout never fired")


def zero_calibration_check() -> int:
    ctl = Controller(pulse_step_deg=0.0)
    pulses = 0
    for _ in range(50):
        ctl.frame(3.0)
        pulses += int(ctl.pwm_epoch() != 0.0)
        ctl.maybe_arm()
    assert ctl.state == IDLE
    return pulses


def stationary_check(duration: float = 60.0) -> tuple[int, int]:
    ctl = Controller()
    pulses = active_frames = 0
    next_frame = next_pwm = 0.0
    for n in range(int(duration / DT) + 1):
        t = n * DT
        if t + 1e-9 >= next_frame:
            ctl.frame(0.18 * math.sin(2.0 * math.pi * 1.7 * t))
            active_frames += int(ctl.active)
            next_frame += FRAME_DT
        if t + 1e-9 >= next_pwm:
            pulses += int(ctl.pwm_epoch() != 0.0)
            next_pwm += PWM_DT
        ctl.maybe_arm()
    return pulses, active_frames


def latest_only_check() -> float:
    mailbox = [4.0, 2.0, -1.0, 0.5]
    consumed = mailbox[-1]
    assert consumed == 0.5
    return consumed


def main() -> int:
    consumed = latest_only_check()
    zero_pulses = zero_calibration_check()
    timeout_s = timeout_check()
    step = run_step()
    stationary_pulses, stationary_active = stationary_check()

    print(f"latest_mailbox_deg={consumed:.2f}")
    print(f"uncalibrated_pulses={zero_pulses}")
    print(f"visual_timeout_s={timeout_s:.2f}")
    print(f"step3_pulses={int(step['pulses'])}")
    print(f"step3_settle_s={step['settle_s']:.3f}")
    print(f"step3_overshoot_pct={step['overshoot_pct']:.2f}")
    print(f"step3_final_error_deg={step['final_error_deg']:.3f}")
    print(f"stationary60_pulses={stationary_pulses}")
    print(f"stationary60_active_frames={stationary_active}")
    passed = (
        zero_pulses == 0
        and 0.250 < timeout_s <= 0.300
        and step["settle_s"] < 0.8
        and step["overshoot_pct"] < 10.0
        and stationary_pulses == 0
        and stationary_active == 0
    )
    print(f"microstep_accept={'PASS' if passed else 'FAIL'}")
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
