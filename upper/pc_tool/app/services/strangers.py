"""陌生人归并：把"同一个人的 N 次抓拍"收拢成一条档案，而不是每 8 秒一条散记录。

现象（改造前）：strangers 表是空的，add_stranger() 从没被调用；events 里陌生人
全是 kind='unrecognized'、stranger_id 为空，约每 8 秒一条，谁是谁完全看不出来。

现在的两级判定：
1) 先跟**已建档**的陌生人比（余弦 >= stranger_threshold 就算同一个人）；
2) 没命中就先攒着，同一位置连续 stranger_cluster_frames 帧都稳定，才新建档案。
   这样单帧的模糊/侧脸不会凭空造出一堆"假陌生人"。

纯函数部分（cluster_existing / PendingClusters）不碰数据库，可直接单测。
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np

# 位置分桶：把画面切成 80px 的格子，同格里的人才可能是"同一个待确认对象"
BUCKET_PX = 80


def position_key(box: Sequence[int]) -> Tuple[int, int]:
    x, y, w, h = box
    return (int(round((x + w / 2.0) / BUCKET_PX)), int(round((y + h / 2.0) / BUCKET_PX)))


def _l2(vector) -> Optional[np.ndarray]:
    if vector is None:
        return None
    data = np.asarray(vector, dtype=np.float32).reshape(-1)
    norm = float(np.linalg.norm(data))
    if not np.isfinite(norm) or norm <= 1e-9:
        return None
    return data / norm


def cluster_existing(
    vector,
    records: Sequence[dict],
    threshold: float = 0.60,
    descriptor: str = "",
) -> Tuple[Optional[str], float]:
    """在已建档的陌生人里找最像的一个，返回 (stranger_id, 余弦)。

    只跟同一 descriptor 版本的档案比：HOG 与 ONNX 特征的坐标原点不同，
    混着比会得出"0.9 但其实是两个人"的荒唐结论。
    """
    probe = _l2(vector)
    if probe is None:
        return None, 0.0
    best_id, best_score = None, 0.0
    for record in records:
        if descriptor and record.get("descriptor") and record["descriptor"] != descriptor:
            continue
        if not record.get("embedding_ok", True):
            continue
        reference = _l2(record.get("embedding"))
        if reference is None or reference.size != probe.size:
            continue
        score = float(np.dot(probe, reference))
        if score > best_score:
            best_id, best_score = record.get("stranger_id"), score
    if best_score < threshold:
        return None, best_score
    return best_id, best_score


@dataclass
class _Pending:
    vectors: List[np.ndarray] = field(default_factory=list)
    first_seen: float = 0.0
    last_seen: float = 0.0

    def average(self) -> np.ndarray:
        stacked = np.stack(self.vectors, axis=0)
        mean = stacked.mean(axis=0)
        norm = float(np.linalg.norm(mean))
        return mean / norm if norm > 1e-9 else mean


class PendingClusters:
    """"可能是新陌生人"的暂存区：同一位置连续稳定 N 帧才返回已确认的特征。"""

    def __init__(self, confirm_frames: int = 3, merge_threshold: float = 0.60,
                 ttl: float = 6.0) -> None:
        self.confirm_frames = max(1, int(confirm_frames))
        self.merge_threshold = float(merge_threshold)
        self.ttl = float(ttl)
        self._items: Dict[Tuple[int, int], _Pending] = {}

    def reset(self) -> None:
        self._items.clear()

    def _expire(self, now: float) -> None:
        for key in [k for k, item in self._items.items() if now - item.last_seen > self.ttl]:
            self._items.pop(key, None)

    def feed(self, key: Tuple[int, int], vector, now: Optional[float] = None) -> Optional[np.ndarray]:
        """喂一帧；攒够且稳定就返回确认向量（并清空该位置），否则返回 None。"""
        probe = _l2(vector)
        if probe is None:
            return None
        now = time.monotonic() if now is None else float(now)
        self._expire(now)
        item = self._items.get(key)
        if item is None:
            item = _Pending(first_seen=now, last_seen=now)
            self._items[key] = item
        elif item.vectors:
            similarity = float(np.dot(probe, item.average()))
            if similarity < self.merge_threshold:
                # 同格换人了：以新特征重新计数，不把两个人平均成一个
                item.vectors.clear()
                item.first_seen = now
        item.vectors.append(probe)
        item.last_seen = now
        if len(item.vectors) > self.confirm_frames:
            item.vectors = item.vectors[-self.confirm_frames:]
        if len(item.vectors) < self.confirm_frames:
            return None
        confirmed = item.average()
        self._items.pop(key, None)
        return confirmed

    def pending_count(self) -> int:
        return len(self._items)
