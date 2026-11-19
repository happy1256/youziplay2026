"""Five-frame enrollment using the same embedding/export contract."""
from __future__ import annotations

from typing import List, Sequence

import numpy as np

from .vision_embedding import descriptor_for, embedding


def enroll(store, owner_id, name, frames, model_kind, model):
    if len(frames) != 5:
        raise ValueError("board format requires exactly five frames")
    vectors = embedding_batch(model_kind, model, frames)
    if len(vectors) != 5:
        raise ValueError("embedding_batch returned %d vectors for 5 frames" % len(vectors))
    vector = np.mean(np.stack(vectors), axis=0).astype(np.float32)
    norm = float(np.linalg.norm(vector))
    if not np.isfinite(norm) or norm <= 0:
        raise ValueError("enrollment produced an invalid zero embedding")
    vector = vector / norm
    store.save_owner(owner_id, name, vector, descriptor=descriptor_for(model_kind))
    return vector


def embedding_batch(kind, model, frames: Sequence[np.ndarray]) -> List[np.ndarray]:
    """登记用：5 帧合成一个 batch 推理；后端不支持 batch 时自动逐张回退。"""
    from .vision_embedding import embedding_batch as batched

    return batched(kind, model, frames)


def mean_vector(vectors: Sequence[np.ndarray]) -> np.ndarray:
    """多帧特征取均值并重新归一化（登记、时序平滑共用同一口径）。"""
    stacked = np.stack([np.asarray(item, np.float32).reshape(-1) for item in vectors], axis=0)
    averaged = stacked.mean(axis=0)
    norm = float(np.linalg.norm(averaged))
    if not np.isfinite(norm) or norm <= 0:
        raise ValueError("cannot average zero vectors")
    return (averaged / norm).astype(np.float32)
