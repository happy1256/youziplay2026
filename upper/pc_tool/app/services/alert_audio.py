"""Pre-rendered alert-audio cache.

Why cache: espeak/piper synthesis has latency; when a knife is detected we must
speak *immediately*. So the alert phrases are synthesised to WAV once and cached
on disk, then played with ``speaker.enqueue_file(path)`` for near-zero latency.
Text, voice, speaker, endpoint and speed are all included in the cache key.

- Cache dir: ``<root>/alerts/class_<id>-<fingerprint>.wav`` + ``manifest.json``
- Synthesis prefers the local piper service (``/synthesize``), falls back to
  ``espeak-ng -w``.
- Thread-safe: one lock guards the manifest.

This module intentionally keeps ASCII-only source so it is safe to write under
any system locale; user-facing Chinese text lives in config/UI files.
"""
from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.request
from contextlib import nullcontext
from pathlib import Path
from typing import Dict, Optional


def _text_hash(text: str) -> str:
    return hashlib.sha1(text.strip().encode("utf-8")).hexdigest()


class AlertAudioCache:
    def __init__(
        self,
        root: Path,
        endpoint: str = "http://127.0.0.1:8179",
        length_scale: float = 1.25,
        volume: float = 0.6,
        engine: str = "piper",
        espeak_voice: str = "cmn",
        espeak_speed: int = 165,
        piper_voice: str = "auto",
        piper_speaker_id: int = 0,
    ) -> None:
        self.dir = Path(root) / "alerts"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.manifest_path = self.dir / "manifest.json"
        self.endpoint = (endpoint or "").rstrip("/")
        self.length_scale = float(length_scale)
        self.volume = max(0.05, min(1.0, float(volume)))
        self.engine = engine or "piper"
        self.espeak_voice = espeak_voice or "cmn"
        self.espeak_speed = int(espeak_speed)
        self.piper_voice = str(piper_voice or "auto").strip() or "auto"
        self.piper_speaker_id = int(piper_speaker_id)
        self._lock = threading.RLock()
        self._revision = 0
        self._manifest: Dict[str, dict] = self._load()
        self.phrases: Dict[int, str] = {}

    def apply_config(self, cfg) -> None:
        """Update settings only; rendering/prewarming belongs on a worker."""
        with self._lock:
            previous = self._settings()
            self.endpoint = (getattr(cfg, "piper_endpoint", self.endpoint) or "").rstrip("/")
            self.length_scale = float(getattr(cfg, "piper_length_scale", self.length_scale))
            self.volume = max(.05, min(1., float(getattr(cfg, "volume", self.volume*100.))/100.))
            self.engine = getattr(cfg, "engine", self.engine) or "piper"
            self.espeak_voice = getattr(cfg, "voice", self.espeak_voice) or "cmn"
            self.espeak_speed = int(getattr(cfg, "speed", self.espeak_speed))
            self.piper_voice = str(getattr(cfg, "piper_voice", self.piper_voice) or "auto").strip() or "auto"
            self.piper_speaker_id = int(getattr(cfg, "piper_speaker_id", self.piper_speaker_id))
            if previous != self._settings():self._revision += 1

    def _settings(self):
        return dict(engine=self.engine, endpoint=self.endpoint,
                    length_scale=self.length_scale, volume=self.volume,
                    piper_voice=self.piper_voice, piper_speaker_id=self.piper_speaker_id,
                    espeak_voice=self.espeak_voice, espeak_speed=self.espeak_speed)

    @staticmethod
    def _digest(text, settings):
        return hashlib.sha256(json.dumps([text.strip(), settings],
            sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:24]

    def set_phrases(self, mapping: Dict[int, str]) -> None:
        """Live phrase map so text edits take effect without restarting the worker."""
        self.phrases = {int(k): str(v) for k, v in (mapping or {}).items()}

    def phrase_for(self, class_id: int) -> Optional[str]:
        return self.phrases.get(int(class_id))

    # ------------------------------------------------------------ manifest
    def _load(self) -> Dict[str, dict]:
        try:
            return json.loads(self.manifest_path.read_text("utf-8"))
        except Exception:
            return {}

    def _save(self) -> None:
        try:
            self.manifest_path.write_text(
                json.dumps(self._manifest, ensure_ascii=False, indent=2), "utf-8"
            )
        except Exception:
            pass

    def path_for(self, class_id: int, digest=None) -> Path:
        if digest is None:
            with self._lock:
                text = self.phrases.get(int(class_id), self._manifest.get(str(int(class_id)), {}).get("text", ""))
                digest = self._digest(text, self._settings())
        return self.dir / ("class_%s-%s.wav" % (int(class_id), digest))

    # ------------------------------------------------------------ synth
    def _synth(self, text: str) -> bytes:
        with self._lock:settings = self._settings()
        if settings["engine"] == "piper" and settings["endpoint"]:
            try:
                payload = json.dumps({
                    "text": text, "language": "zh",
                    "length_scale": settings["length_scale"], "volume": settings["volume"],
                    "voice": settings["piper_voice"], "speaker_id": settings["piper_speaker_id"],
                }).encode("utf-8")
                req = urllib.request.Request(
                    settings["endpoint"] + "/synthesize", data=payload,
                    headers={"Content-Type": "application/json"},
                )
                with urllib.request.urlopen(req, timeout=25) as resp:
                    audio = resp.read()
                if audio.startswith(b"RIFF") and len(audio) > 1000:
                    return audio
                raise RuntimeError("Piper returned an invalid WAV")
            except Exception:
                # An explicit voice choice must never be replaced silently.
                if settings["piper_voice"] != "auto":raise
        elif settings["engine"] == "piper" and settings["piper_voice"] != "auto":
            raise RuntimeError("Piper endpoint is missing for the selected voice")

        exe = shutil.which("espeak-ng") or shutil.which("espeak")
        if not exe:
            raise RuntimeError("no TTS engine available (piper down and espeak-ng missing)")
        tmp_path = None
        try:
            with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
                tmp_path = tmp.name
            subprocess.run(
                [exe, "-v", "cmn" if settings["engine"] == "piper" else settings["espeak_voice"],
                 "-s", str(settings["espeak_speed"]),
                 "-w", tmp_path, text],
                check=True, timeout=20,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            data = Path(tmp_path).read_bytes()
            if not data.startswith(b"RIFF") or len(data) < 1000:
                raise RuntimeError("espeak produced invalid WAV")
            return data
        finally:
            if tmp_path:
                try:
                    Path(tmp_path).unlink()
                except Exception:
                    pass

    # ------------------------------------------------------------ public
    def ensure(self, class_id: int, text: str) -> Optional[Path]:
        """Ensure the cached WAV matches *text*; re-synthesise if needed."""
        text = (text or "").strip()
        if not text:
            return None
        key = str(int(class_id))
        with self._lock:
            settings = self._settings()
            revision = self._revision
            digest = self._digest(text, settings)
            path = self.path_for(class_id, digest)
            entry = self._manifest.get(key)
            if (entry and entry.get("hash") == digest
                    and path.is_file() and path.stat().st_size > 1000):
                return path
        audio = self._synth(text)          # synth outside lock: don't block other classes
        with self._lock:
            if revision != self._revision or settings != self._settings():
                return None  # Old in-flight audio cannot fill the new voice cache.
            # Fingerprinted paths also protect an already queued old utterance
            # from being overwritten by a different voice/speed for this class.
            with tempfile.NamedTemporaryFile(dir=self.dir, suffix=".tmp", delete=False) as stream:
                stream.write(audio)
                temporary = Path(stream.name)
            temporary.replace(path)
            self._manifest[key] = {
                "text": text, "hash": digest, "file": path.name,
                "engine": settings["engine"], "settings": settings, "updated": time.time(),
            }
            self._save()
        return path

    def play(self, speaker, class_id: int, text: str) -> bool:
        """Play cached file first; fall back to live synthesis on failure."""
        with self._lock:
            revision = self._revision
            settings = self._settings()
        speaker_revision = getattr(speaker, "_revision", None)
        path = None
        try:
            path = self.ensure(class_id, text)
        except Exception:
            path = None
        with self._lock:
            if revision != self._revision or settings != self._settings():return False
        with getattr(speaker, "_lock", nullcontext()):
            if speaker_revision != getattr(speaker, "_revision", None):return False
            # The speaker and independent alert pipeline may be applied in two
            # consecutive steps. During that gap, use its current live pipeline.
            matching = all(getattr(speaker, name, value) == value for name, value in (
                ("piper_voice",settings["piper_voice"]),("piper_speaker_id",settings["piper_speaker_id"]),
                ("piper_endpoint",settings["endpoint"]),("piper_length_scale",settings["length_scale"]),
                ("engine",settings["engine"]),("volume",settings["volume"]*100.)))
            if path is not None and matching:
                try:
                    if hasattr(speaker,'enqueue_alert'):return bool(speaker.enqueue_alert(path=path))
                    if speaker.enqueue_file(path):return True
                except Exception:pass
            try:
                if hasattr(speaker,'enqueue_alert'):return bool(speaker.enqueue_alert(text=text))
                return bool(speaker.enqueue(text))
            except Exception:return False

    def regenerate(self, mapping: Dict[int, str]) -> Dict[int, Optional[str]]:
        """Batch regenerate (used by the settings page 'save and regenerate')."""
        result: Dict[int, Optional[str]] = {}
        for cid, text in mapping.items():
            try:
                p = self.ensure(cid, text)
                result[cid] = str(p) if p else None
            except Exception:
                result[cid] = None
        return result

    def status(self) -> str:
        return "alert-audio cache: %d entries" % len(self._manifest)
