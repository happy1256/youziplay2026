"""Discover complete Piper voices without importing Piper or loading ONNX models."""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re
from typing import Iterable


def _integer(value: object, minimum: int = 0) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= minimum


def _inside(path: Path, roots: tuple[Path, ...]) -> bool:
    return any(path.is_relative_to(root) for root in roots)


def _voice_id(value: str) -> bool:
    return (bool(value) and len(value) <= 160 and value == value.strip()
            and value not in {".", "..", "auto"}
            and not any(char in value for char in "/\\:\x00"))


def _language(metadata: dict, model_id: str) -> str:
    language = metadata.get("language", {})
    code = (language.get("code") or language.get("family")) if isinstance(language, dict) else language
    if not isinstance(code, str) or not code:
        code = model_id.split("-", 1)[0]
    code = code.replace("_", "-").lower().split("-", 1)[0]
    if not re.fullmatch(r"[a-z]{2,3}", code):
        raise ValueError("Piper voice has no valid language")
    return code


@dataclass(frozen=True)
class Voice:
    id: str
    name: str
    language: str
    speakers: tuple[tuple[int, str], ...]
    model_path: Path
    config_path: Path
    signature: tuple[int, int, int, int]
    legacy_name: str

    def public(self) -> dict:
        # File paths and model internals stay on the server.
        return {"id": self.id, "name": self.name, "language": self.language,
                "speakers": [{"id": number, "name": name} for number, name in self.speakers]}


class VoiceCatalog:
    """Only exact catalog IDs can select models in explicitly allowed directories."""

    def __init__(self, zh: str | Path, en: str | Path, voice_dirs: Iterable[str | Path] = ()):
        requested = {"zh": Path(zh).expanduser().absolute(),
                     "en": Path(en).expanduser().absolute()}
        directories = [path.parent for path in requested.values()]
        directories.extend(Path(path).expanduser().absolute() for path in voice_dirs)
        self.roots = tuple(dict.fromkeys(path.resolve() for path in directories if path.is_dir()))
        self._voices: dict[str, Voice] = {}
        self._defaults = requested
        self.default_voices: dict[str, str] = {}
        self.refresh()
        for language in requested:
            if language not in self.default_voices:
                raise ValueError(f"missing or invalid {language} default Piper voice")

    def _read(self, candidate: Path) -> Voice:
        if candidate.suffix != ".onnx" or not _voice_id(candidate.stem):
            raise ValueError("invalid voice filename")
        config_candidate = candidate.with_name(candidate.name + ".json")
        model = candidate.resolve(strict=True)
        config = config_candidate.resolve(strict=True)
        if not _inside(model, self.roots) or not _inside(config, self.roots):
            raise ValueError("voice escapes model directories")
        if not model.is_file() or not config.is_file():
            raise ValueError("incomplete voice")
        model_stat, config_stat = model.stat(), config.stat()
        if model_stat.st_size <= 0 or not 0 < config_stat.st_size <= 1024 * 1024:
            raise ValueError("invalid voice files")
        metadata = json.loads(config.read_text(encoding="utf-8"))
        if not isinstance(metadata, dict):
            raise ValueError("invalid Piper metadata")
        audio = metadata.get("audio")
        symbols = metadata.get("num_symbols")
        phonemes = metadata.get("phoneme_id_map")
        count = metadata.get("num_speakers")
        if (not isinstance(audio, dict) or not _integer(audio.get("sample_rate"), 1)
                or audio["sample_rate"] > 384000 or not _integer(symbols, 1)
                or not isinstance(phonemes, dict) or not phonemes
                or not _integer(count, 1) or count > 100000):
            raise ValueError("invalid Piper audio/phoneme/speaker metadata")
        for phoneme, values in phonemes.items():
            if (not isinstance(phoneme, str) or not isinstance(values, list) or not values
                    or any(not _integer(number) or number >= symbols for number in values)):
                raise ValueError("invalid Piper phoneme map")
        if any(symbol not in phonemes for symbol in ("_", "^", "$")):
            raise ValueError("missing Piper control phonemes")
        phoneme_type = metadata.get("phoneme_type", "espeak")
        if phoneme_type not in {"espeak", "text"}:
            raise ValueError("unsupported Piper phoneme type")
        if phoneme_type == "espeak":
            espeak = metadata.get("espeak")
            if not isinstance(espeak, dict) or not isinstance(espeak.get("voice"), str) or not espeak["voice"]:
                raise ValueError("missing Piper espeak metadata")
        mapping = metadata.get("speaker_id_map", {})
        if not isinstance(mapping, dict):
            raise ValueError("invalid Piper speaker map")
        names: dict[int, list[str]] = {}
        for name, number in mapping.items():
            if not isinstance(name, str) or not name or not _integer(number) or number >= count:
                raise ValueError("invalid Piper speaker ID")
            names.setdefault(number, []).append(name)
        speakers = tuple((number, " / ".join(sorted(names[number])) if number in names
                          else ("默认" if count == 1 else f"Speaker {number}")) for number in range(count))
        language = _language(metadata, candidate.stem)
        native = metadata.get("language", {})
        native = native.get("name_native", language) if isinstance(native, dict) else language
        dataset = metadata.get("dataset")
        dataset = dataset if isinstance(dataset, str) and dataset.strip() else candidate.stem
        quality = audio.get("quality")
        readable = " · ".join(str(part) for part in (dataset, native, quality) if part)
        signature = (model_stat.st_mtime_ns, model_stat.st_size,
                     config_stat.st_mtime_ns, config_stat.st_size)
        return Voice(candidate.stem, readable, language, speakers, model, config, signature,
                     f"{language}-{dataset}")

    def refresh(self) -> None:
        found: dict[str, Voice] = {}
        ambiguous: set[str] = set()
        for root in self.roots:
            try:
                candidates = sorted(root.rglob("*.onnx"))
            except OSError:
                continue
            for candidate in candidates:
                try:
                    voice = self._read(candidate)
                except (OSError, ValueError, TypeError, RuntimeError):
                    continue
                if voice.id in found and found[voice.id].model_path != voice.model_path:
                    ambiguous.add(voice.id)
                else:
                    found[voice.id] = voice
        self._voices = {key: value for key, value in found.items() if key not in ambiguous}
        defaults = {}
        for language, candidate in self._defaults.items():
            try:
                resolved = candidate.resolve(strict=True)
            except (OSError, RuntimeError):
                continue
            voice = self._voices.get(candidate.stem)
            if voice and voice.model_path == resolved and voice.language == language:
                defaults[language] = voice.id
        self.default_voices = defaults

    def payload(self) -> dict:
        return {"voices": [voice.public() for voice in sorted(self._voices.values(), key=lambda voice: voice.id)],
                "default_voices": dict(self.default_voices)}

    def select(self, voice_id: object = "auto", language: object = "en") -> Voice:
        if voice_id is None or voice_id == "" or voice_id == "auto":
            if not isinstance(language, str):
                raise ValueError("invalid voice language")
            code = language.replace("_", "-").lower().split("-", 1)[0]
            voice_id = self.default_voices.get(code)
            if voice_id is None:
                raise ValueError("no default voice for this language")
        if not isinstance(voice_id, str) or not _voice_id(voice_id) or voice_id not in self._voices:
            raise ValueError("unknown voice ID; use GET /voices")
        voice = self._voices[voice_id]
        try:
            current = self._read(self._defaults[voice.language] if
                                 self.default_voices.get(voice.language) == voice_id else voice.model_path)
        except (OSError, ValueError, TypeError, RuntimeError) as exc:
            raise ValueError("selected voice is unavailable") from exc
        if current.id != voice.id or current.model_path != voice.model_path:
            raise ValueError("selected voice changed; refresh the catalog")
        return current

    def health(self) -> dict:
        return {"status": "ok", "voices": [self._voices[voice_id].legacy_name
                for voice_id in self.default_voices.values()],
                "default_voices": dict(self.default_voices)}
