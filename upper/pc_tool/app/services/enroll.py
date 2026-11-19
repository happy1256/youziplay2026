"""住户登记：采样 5 帧 + 512 维特征，格式与 face_collector 板端一致。

5 帧的要求来自 opi_host/enrollment.py（板端格式要求恰好 5 帧），
所以这里只负责"凑够 5 张清晰帧"，特征计算仍然走原来的 embedding 实现。
"""
from __future__ import annotations

import time
from typing import Callable, List, Optional

ENROLL_FRAMES = 5


class EnrollmentCancelled(RuntimeError):
    """Enrollment was stopped before saving its identity record."""


def _check_cancelled(cancelled):
    if cancelled is not None and cancelled():
        raise EnrollmentCancelled('采集已取消，未保存本次住户登记记录')


def _pause(seconds, cancelled):
    deadline = time.monotonic() + max(0.0, seconds)
    while time.monotonic() < deadline:
        _check_cancelled(cancelled)
        time.sleep(min(.03, max(0., deadline - time.monotonic())))


def check_blink(vision, camera, cancelled=None, on_status=None, timeout=15.0):
    """Check blink from the existing analyzer's latest landmarks; never open a camera.

    The optional fallback is for older embedded adapters without a shared
    landmark reader. It calls the same serialized pipeline used by enrollment.
    """
    from denseface_upgrade.liveness import BlinkChallenge, BlinkConfig
    from denseface_upgrade.integration import latest_exposure

    dense = getattr(vision, '_dense', None)
    if dense is None:
        raise RuntimeError('眨眼检查需要478点模型；请等待稠密人脸模型就绪')
    challenge = BlinkChallenge(BlinkConfig(timeout_seconds=float(timeout)))
    reader = getattr(vision, 'latest_landmark_sample', None)
    previous_exposure = None
    last_message = None
    while True:
        _check_cancelled(cancelled)
        if callable(reader):
            samples, age_ms, stale, exposure, _shape = reader()
            if stale:
                samples, age_ms = [], float('inf')
        else:
            frame, age, exposure = latest_exposure(camera)
            samples = []
            age_ms = age * 1000.0
            if frame is not None and age_ms <= 300.0 and exposure != previous_exposure:
                samples = dense.pipeline.prepare(frame)
            elif exposure == previous_exposure:
                # Keep the same landmark observation for deduplication; no
                # expensive repeat detection of an unchanged exposure.
                samples = []
        result = challenge.update(samples, exposure, age_ms)
        previous_exposure = exposure
        if on_status is not None and result.message != last_message:
            on_status(result.message)
            last_message = result.message
        if result.passed:
            _check_cancelled(cancelled)
            return challenge.sample
        if result.stage == 'timeout':
            raise TimeoutError(result.message)
        _pause(.03, cancelled)


def capture_frames(
    camera,
    count: int = ENROLL_FRAMES,
    interval: float = 0.25,
    timeout: float = 15.0,
    progress: Optional[Callable[[int, int], None]] = None,
    validator=None,
    cancelled=None,
) -> List[object]:
    """从相机服务抓取 count 张最新帧；超时抛 TimeoutError，避免界面无限等待。"""
    frames: List[object] = []
    last_examined_exposure = None
    deadline = time.monotonic() + timeout
    while len(frames) < count:
        _check_cancelled(cancelled)
        if time.monotonic() > deadline:
            raise TimeoutError("采集超时：%d 秒内只拿到 %d/%d 帧" % (timeout, len(frames), count))
        from denseface_upgrade.integration import latest_exposure
        frame, age, exposure = latest_exposure(camera)
        good = frame is not None and age < 0.5 and exposure != last_examined_exposure
        if good:
            # A rejected exposure must not repeatedly run MediaPipe/SFace while
            # waiting for a new camera frame. Count only accepted frames below.
            last_examined_exposure = exposure
        if good and validator is not None:
            good = bool(validator(frame))
        if good:
            frames.append(frame.copy())
            if progress:
                progress(len(frames), count)
            _pause(interval, cancelled)
        else:
            _pause(0.05, cancelled)
    _check_cancelled(cancelled)
    return frames


def capture_dense_frames(vision, count=ENROLL_FRAMES, interval=.8, timeout=15.,
                         progress=None, cancelled=None, reference=None):
    """Collect independent, quality-accepted samples from the existing analyzer.

    Each frame and sample must come from the same published exposure. Keep the
    original immutable frame reference so registration can verify provenance;
    this consumer never calls MediaPipe or opens/reads another camera.
    """
    import math
    from denseface_upgrade.matching import cosine_similarity

    dense = getattr(vision, '_dense', None)
    reader = getattr(vision, 'latest_enrollment_sample', None)
    if dense is None or not callable(reader):
        raise RuntimeError('住户采集需要共享视觉结果，请等待检测服务就绪')
    if (not isinstance(count, int) or count <= 0 or not math.isfinite(float(timeout))
            or timeout <= 0 or not math.isfinite(float(interval)) or interval < 0):
        raise ValueError('采集数量、间隔或超时配置无效')
    frames, accepted = [], []
    examined_exposures = set()
    deadline = time.monotonic() + timeout
    while len(frames) < count:
        _check_cancelled(cancelled)
        if time.monotonic() > deadline:
            raise TimeoutError('采集超时：仅取得%d/%d张新鲜清晰单人画面，请正对镜头并让其他人离开采集区域'
                               % (len(frames), count))
        frame, samples, age_ms, stale, exposure = reader()
        good = (frame is not None and exposure is not None and not stale
                and math.isfinite(float(age_ms)) and 0 <= age_ms <= 300.
                and exposure not in examined_exposures)
        if good:
            # Rejected quality/face-count exposures must not be reconsidered
            # repeatedly while the camera/analyzer are waiting for new work.
            examined_exposures.add(exposure)
            good = len(samples) == 1 and bool(samples[0].quality.ok)
        if good:
            sample = samples[0]
            if (getattr(sample, 'source_frame', None) is not frame
                    or getattr(sample, 'pipeline_descriptor', None) != dense.descriptor):
                raise ValueError('共享采集画面与人脸结果来源不一致，请重启检测后重新采集')
            if reference is not None:
                vector = dense.pipeline.encode(sample)
                _check_cancelled(cancelled)
                minimum = float(dense.config.get('enrollment_consistency', .35))
                if cosine_similarity(reference, vector) < minimum:
                    raise ValueError('眨眼后的人脸与采集对象不一致，请同一人重新采集')
            frames.append(frame)
            accepted.append(sample)
            if progress is not None:
                progress(len(frames), count)
            if len(frames) < count:
                _pause(min(interval, max(0., deadline-time.monotonic())), cancelled)
        else:
            _pause(.05, cancelled)
    _check_cancelled(cancelled)
    return frames, accepted


def enroll_owner(store, vision, owner_id: str, name: str, frames: List[object], gender: str = "", phone: str = "", cancelled=None, prepared_samples=None):
    """登记住户：写特征 + 登记照 + 历史事件。

    解决的现象：采集完只有 owners 一条特征，"识别历史/面部管理"里看不到任何记录，
    事后也没法回看"这张脸采集时是什么样"。
    """
    _check_cancelled(cancelled)
    # DENSEFACE_V1: full camera frames go through the same detector/alignment as recognition.
    if getattr(vision, '_dense', None) is not None:
        try:
            return vision._dense.enroll(store, owner_id, name, frames, gender, phone,
                                        cancelled=cancelled, prepared_samples=prepared_samples)
        except InterruptedError as exc:
            raise EnrollmentCancelled(str(exc)) from None
    from opi_host.enrollment import enroll

    vector = enroll(store, owner_id, name, frames, vision.model_kind or "fallback", vision.model)

    photo_path = None
    try:
        # 取中间那一帧当登记照，面部管理里可以直接回看
        middle = frames[len(frames) // 2]
        photo_path = store.archive(middle, prefix="enroll_%s" % owner_id, source="enroll")
    except Exception:
        photo_path = None
    try:
        store.update_owner_profile(owner_id, name, gender, phone, photo_path)
    except Exception:
        store.update_owner_profile(owner_id, name, gender, phone)
    try:
        store.add_event(
            "system",
            owner_id=owner_id,
            name="登记住户 %s" % name,
            score=1.0,
            snap_path=photo_path,
        )
    except Exception:
        pass
    return {"vector": vector, "photo_path": photo_path}
