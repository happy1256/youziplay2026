#!/usr/bin/env python3
"""Piper HTTP synthesis with a verified catalog and two lazily loaded voices."""
from __future__ import annotations

import argparse
from collections import OrderedDict
import io
import json
import math
import threading
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    from .piper_catalog import VoiceCatalog
except ImportError:  # Direct ``python scripts/piper_server.py`` execution.
    from piper_catalog import VoiceCatalog


def _load_voice(model_path):
    from piper import PiperVoice
    return PiperVoice.load(str(model_path))


def _synthesis_config(**values):
    from piper import SynthesisConfig
    return SynthesisConfig(**values)


def _bounded_number(value, low: float, high: float, name: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"invalid {name}")
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"invalid {name}") from exc
    if not math.isfinite(number):
        raise ValueError(f"invalid {name}")
    return max(low, min(high, number))


class PiperService:
    def __init__(self, catalog: VoiceCatalog, voice_loader=None, config_factory=None):
        self.catalog = catalog
        self._load = voice_loader or _load_voice
        self._config = config_factory or _synthesis_config
        self._lock = threading.Lock()
        self._loaded = OrderedDict()
        self._closed = False

    def synthesize(self, data: dict) -> bytes:
        if not isinstance(data, dict):
            raise ValueError("JSON object required")
        text = data.get("text", "")
        if not isinstance(text, str) or not text.strip():
            raise ValueError("text is empty")
        length_scale = _bounded_number(data.get("length_scale", 1.25), .5, 2.5, "length_scale")
        volume = _bounded_number(data.get("volume", .6), .05, 1., "volume")
        with self._lock:
            if self._closed:
                raise ValueError("synthesis service is closed")
            voice = self.catalog.select(data.get("voice", "auto"), data.get("language", "en"))
            settings = {"length_scale": length_scale, "volume": volume}
            speaker = data.get("speaker_id")
            if speaker is not None:
                if (not isinstance(speaker, int) or isinstance(speaker, bool)
                        or speaker not in {number for number, _ in voice.speakers}):
                    raise ValueError("invalid speaker_id for selected voice")
                settings["speaker_id"] = speaker
            cached = self._loaded.get(voice.id)
            if cached is None or cached[0] != (voice.model_path, voice.signature):
                # Serialized loading/synthesis keeps eviction away from active inference.
                self._loaded.pop(voice.id, None)
                cached = None
                while len(self._loaded) >= 2:
                    self._loaded.popitem(last=False)
                model = self._load(voice.model_path)
                self._loaded[voice.id] = ((voice.model_path, voice.signature), model)
            else:
                model = cached[1]
            self._loaded.move_to_end(voice.id)
            while len(self._loaded) > 2:
                self._loaded.popitem(last=False)
            config = self._config(**settings)
            output = io.BytesIO()
            with wave.open(output, "wb") as stream:
                model.synthesize_wav(text.strip(), stream, syn_config=config)
            return output.getvalue()

    def voices(self) -> dict:
        with self._lock:
            self.catalog.refresh()
            return self.catalog.payload()

    def health(self) -> dict:
        with self._lock:
            return self.catalog.health()

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._loaded.clear()


def make_handler(service: PiperService):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *values):
            pass

        def reply(self, status, payload, content_type="application/json; charset=utf-8"):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def json_reply(self, status, value):
            self.reply(status, json.dumps(value, ensure_ascii=False).encode("utf-8"))

        def do_GET(self):
            if self.path == "/health":
                self.json_reply(200, service.health())
            elif self.path == "/voices":
                self.json_reply(200, service.voices())
            else:
                self.json_reply(404, {"error": "not found"})

        def do_POST(self):
            if self.path != "/synthesize":
                return self.json_reply(404, {"error": "not found"})
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if size <= 0 or size > 65536:
                    raise ValueError("invalid request size")
                payload = self.rfile.read(size)
                if len(payload) != size:
                    raise ValueError("incomplete request")
                result = service.synthesize(json.loads(payload))
                self.reply(200, result, "audio/wav")
            except (ValueError, TypeError, OverflowError, UnicodeError) as exc:
                self.json_reply(400, {"error": str(exc)})
            except Exception:
                self.json_reply(500, {"error": "Piper synthesis failed"})

    return Handler


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8179)
    parser.add_argument("--zh", required=True)
    parser.add_argument("--en", required=True)
    parser.add_argument("--voice-dir", action="append", default=[],
                        help="additional directory containing complete Piper ONNX/config pairs")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    catalog = VoiceCatalog(args.zh, args.en, args.voice_dir)
    service = PiperService(catalog)
    server = ThreadingHTTPServer((args.host, args.port), make_handler(service))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        service.close()


if __name__ == "__main__":
    main()
