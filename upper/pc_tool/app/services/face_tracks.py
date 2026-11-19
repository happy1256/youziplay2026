"""Fresh-exposure geometry association and first-appeared face ordering.

This module has no model, camera, GUI, database or identity dependency. It
retains only geometry across a short gap; output always consists of copies of
the *current* real detections. A geometry ID is not a verified person identity.
"""
from copy import copy
from dataclasses import dataclass
import math


@dataclass
class _Track:
    geometry_id: int
    first_seen: float
    last_seen: float
    box: tuple
    matchable: bool = True


def _iou(first, second):
    ax, ay, aw, ah = first
    bx, by, bw, bh = second
    width = max(0., min(ax + aw, bx + bw) - max(ax, bx))
    height = max(0., min(ay + ah, by + bh) - max(ay, by))
    intersection = width * height
    return intersection / max(1e-12, aw * ah + bw * bh - intersection)


class FaceTracks:
    """One-to-one geometric tracks with a non-preemptive primary reservation.

    ``source_at`` is the monotonic exposure timestamp, in seconds; do not pass
    the time a UI callback happened to read the frame. Equal/older timestamps
    return [] without changing any state. Callers should ignore those rejected
    updates rather than publishing them as a new no-face observation.

    Coordinates are normalized using shape[:2], so a capture-resolution change
    alone does not create a different face. Scale and distance gates prevent a
    new much larger face from claiming an old small-face track.

    Ambiguous crossing/overlap is intentionally conservative: current detections
    receive new IDs, while ambiguous old tracks cannot be re-associated later.
    An old primary reservation still lasts until its TTL. During a short gap,
    ``primary_id`` can therefore be absent from the returned entries; the control
    consumer must wait/stop rather than choose a new larger face implicitly.

    TTL expiration is driven by accepted exposure timestamps. Use reset() when
    shutting down/resetting a camera; no wall-clock timer or thread is created.
    """
    def __init__(self, max_age=.8, max_area_ratio=2.0,
                 max_center_distance=.65, ambiguity_margin=.12):
        values = (max_age, max_area_ratio, max_center_distance, ambiguity_margin)
        if not all(math.isfinite(float(value)) for value in values):
            raise ValueError('face tracking limits must be finite')
        if (max_age <= 0 or max_area_ratio <= 1 or max_center_distance <= 0
                or not 0 <= ambiguity_margin < 1):
            raise ValueError('invalid face tracking limits')
        self.max_age = float(max_age)
        self.max_area_ratio = float(max_area_ratio)
        self.max_center_distance = float(max_center_distance)
        self.ambiguity_margin = float(ambiguity_margin)
        self._tracks = {}
        self._next_id = 1
        self._primary_id = None
        self._last_source_at = None

    @property
    def primary_id(self):
        return self._primary_id

    @property
    def last_source_at(self):
        return self._last_source_at

    @property
    def live_ids(self):
        """IDs retained within TTL, including a temporarily missing primary."""
        return tuple(track.geometry_id for track in
                     sorted(self._tracks.values(), key=lambda t: (t.first_seen, t.geometry_id)))

    def reset(self):
        # Do not reuse IDs: a consumer may still hold a snapshot from before the
        # reset and must not confuse its identity with the next new detection.
        self._tracks.clear()
        self._primary_id = None
        self._last_source_at = None

    @staticmethod
    def _shape(shape):
        try:
            height, width = float(shape[0]), float(shape[1])
        except (TypeError, ValueError, IndexError):
            return None
        if not all(math.isfinite(v) and v > 0 for v in (height, width)):
            return None
        return height, width

    @staticmethod
    def _box(entry, shape):
        try:
            raw = tuple(entry.box)
            if len(raw) != 4:
                return None
            x, y, width, height = map(float, raw)
        except (AttributeError, TypeError, ValueError):
            return None
        if not all(math.isfinite(v) for v in (x, y, width, height)) or min(width, height) <= 0:
            return None
        frame_height, frame_width = shape
        x0, y0 = max(0., x), max(0., y)
        x1, y1 = min(frame_width, x + width), min(frame_height, y + height)
        if x1 <= x0 or y1 <= y0:
            return None
        normalized = (x0 / frame_width, y0 / frame_height,
                      (x1 - x0) / frame_width, (y1 - y0) / frame_height)
        return raw, normalized

    def _score(self, old, new):
        area_ratio = new[2] * new[3] / (old[2] * old[3])
        if not 1. / self.max_area_ratio <= area_ratio <= self.max_area_ratio:
            return None
        # Gate width/height too: equal-area but very different aspect ratios
        # should not be mistaken for a continuous face observation.
        width_ratio, height_ratio = new[2] / old[2], new[3] / old[3]
        if not .60 <= width_ratio <= 1.67 or not .60 <= height_ratio <= 1.67:
            return None
        distance = math.hypot(new[0] + new[2] / 2 - old[0] - old[2] / 2,
                              new[1] + new[3] / 2 - old[1] - old[3] / 2)
        diagonal = min(math.hypot(old[2], old[3]), math.hypot(new[2], new[3]))
        relative_distance = distance / max(1e-12, diagonal)
        if relative_distance > self.max_center_distance:
            return None
        proximity = 1. - relative_distance / self.max_center_distance
        scale_penalty = abs(math.log(area_ratio)) / math.log(self.max_area_ratio)
        return .65 * _iou(old, new) + .35 * proximity - .10 * scale_penalty

    def update(self, entries, source_at, shape):
        """Return copied current entries sorted by (first_seen, geometry_id)."""
        try:
            source_at = float(source_at)
        except (TypeError, ValueError):
            return []
        shape = self._shape(shape)
        if (not math.isfinite(source_at) or source_at < 0 or shape is None
                or self._last_source_at is not None and source_at <= self._last_source_at):
            return []
        self._last_source_at = source_at
        self._tracks = {key: track for key, track in self._tracks.items()
                        if source_at - track.last_seen <= self.max_age}
        observations = []
        for entry in entries if entries is not None else ():
            box = self._box(entry, shape)
            if box is not None:
                observations.append((entry, box[0], box[1]))
        old = [track for track in self._tracks.values() if track.matchable]
        # Sparse candidate lists keep this small for the existing max_faces=3.
        by_track = {track.geometry_id: [] for track in old}
        by_observation = {index: [] for index in range(len(observations))}
        for track in old:
            for index, (_, _, box) in enumerate(observations):
                score = self._score(track.box, box)
                if score is not None:
                    by_track[track.geometry_id].append((score, index))
                    by_observation[index].append((score, track.geometry_id))
        for candidates in (*by_track.values(), *by_observation.values()):
            candidates.sort(key=lambda pair: (-pair[0], pair[1]))

        def ambiguous(candidates):
            return (len(candidates) > 1
                    and candidates[0][0] - candidates[1][0] <= self.ambiguity_margin)

        quarantined = set()
        for track_id, candidates in by_track.items():
            if ambiguous(candidates):
                quarantined.add(track_id)
        for candidates in by_observation.values():
            if ambiguous(candidates):
                # Every near-tied contender is unsafe, not just the top two.
                best = candidates[0][0]
                quarantined.update(track_id for score, track_id in candidates
                                   if best - score <= self.ambiguity_margin)
        for track_id in quarantined:
            self._tracks[track_id].matchable = False

        matched = {}
        for index, candidates in by_observation.items():
            if not candidates or ambiguous(candidates):
                continue
            _score, track_id = candidates[0]
            choices = by_track[track_id]
            if track_id in quarantined or not choices or choices[0][1] != index:
                continue
            # Mutual best assignment means each old track is used at most once.
            matched[index] = self._tracks[track_id]

        result = []
        for index, (entry, raw_box, box) in enumerate(observations):
            track = matched.get(index)
            if track is None:
                track = _Track(self._next_id, source_at, source_at, box)
                self._next_id += 1
                self._tracks[track.geometry_id] = track
            else:
                track.box = box
                track.last_seen = source_at
            # A shallow current-observation copy preserves its own optional
            # fields. No previous owner's label/vector is ever stored or copied.
            snapshot = copy(entry)
            snapshot.box = raw_box
            snapshot.geometry_id = track.geometry_id
            snapshot.first_seen = track.first_seen
            result.append(snapshot)

        if self._primary_id not in self._tracks:
            eligible = [track for track in self._tracks.values() if track.matchable]
            first = min(eligible, key=lambda t: (t.first_seen, t.geometry_id), default=None)
            self._primary_id = first.geometry_id if first is not None else None
        for snapshot in result:
            snapshot.is_primary = snapshot.geometry_id == self._primary_id
        result.sort(key=lambda entry: (entry.first_seen, entry.geometry_id))
        return result
