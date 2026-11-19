"""Pre-rendered alert-audio cache.

Why cache: espeak/piper synthesis has latency; when a knife is detected we must
speak *immediately*. So the alert phrases are synthesised to WAV once and cached
on disk, then played with ``speaker.enqueue_file(path)`` for near-zero latency.
Only when the text changes (hash mismatch) is the WAV regenerated.

- Cache dir: ``<root>/alerts/class_<id>.wav`` + ``manifest.json``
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
        self._lock = threading.Lock()
        self._manifest: Dict[str, dict] = self._load()
        self.phrases: Dict[int, str] = {}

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

    def path_for(self, class_id: int) -> Path:
        return self.dir / ("class_%s.wav" % int(class_id))

    # ------------------------------------------------------------ synth
    def _synth(self, text: str) -> bytes:
        if self.engine == "piper" and self.endpoint:
            try:
                payload = json.dumps({
                    "text": text, "language": "zh",
                    "length_scale": self.length_scale, "volume": self.volume,
                }).encode("utf-8")
                req = urllib.request.Request(
                    self.endpoint + "/synthesize", data=payload,
                    headers={"Content-Type": "application/json"},
                )
                with urllib.request.urlopen(req, timeout=25) as resp:
                    audio = resp.read()
                if audio.startswith(b"RIFF") and len(audio) > 1000:
                    return audio
            except Exception:
                pass  # fall back to espeak

        exe = shutil.which("espeak-ng") or shutil.which("espeak")
        if not exe:
            raise RuntimeError("no TTS engine available (piper down and espeak-ng missing)")
        tmp_path = None
        try:
            with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
                tmp_path = tmp.name
            subprocess.run(
                [exe, "-v", self.espeak_voice, "-s", str(self.espeak_speed),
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
        # Cache key includes synth params (engine/length_scale/volume) so a speed change invalidates it.
        digest = "%s|%s|%.3f|%.3f" % (_text_hash(text), self.engine, self.length_scale, self.volume)
        path = self.path_for(class_id)
        with self._lock:
            entry = self._manifest.get(key)
            if (entry and entry.get("hash") == digest
                    and path.is_file() and path.stat().st_size > 1000):
                return path
        audio = self._synth(text)          # synth outside lock: don't block other classes
        with self._lock:
            path.write_bytes(audio)
            self._manifest[key] = {
                "text": text, "hash": digest, "file": path.name,
                "engine": self.engine, "updated": time.time(),
            }
            self._save()
        return path

    def play(self, speaker, class_id: int, text: str) -> bool:
        """Play cached file first; fall back to live synthesis on failure."""
        path = None
        try:
            path = self.ensure(class_id, text)
        except Exception:
            path = None
        if path is not None:
            try:
                if hasattr(speaker,'enqueue_alert'):return bool(speaker.enqueue_alert(path=path))
                if speaker.enqueue_file(path):
                    return True
            except Exception:
                pass
        try:
            if hasattr(speaker,'enqueue_alert'):return bool(speaker.enqueue_alert(text=text))
            return bool(speaker.enqueue(text))
        except Exception:
            return False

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
