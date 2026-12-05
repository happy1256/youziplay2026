"""Test request handling and real WAV framing with fake Piper synthesis, no network."""
import importlib
import io
import json
import sys
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import wave

from scripts import piper_server
from tests.test_piper_catalog import VoiceFilesMixin, write_voice


class FakeVoice:
    def __init__(self, voice_id, calls):
        self.id, self.calls = voice_id, calls

    def synthesize_wav(self, text, stream, syn_config):
        self.calls.append((self.id, text, vars(syn_config)))
        stream.setnchannels(1)
        stream.setsampwidth(2)
        stream.setframerate(22050)
        stream.writeframes(b"\x00\x00" * 8)


class PiperServiceTests(VoiceFilesMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.loaded, self.calls = [], []

        def load(path):
            self.loaded.append(path.stem)
            return FakeVoice(path.stem, self.calls)

        self.service = piper_server.PiperService(self.catalog(), load, SimpleNamespace)
        self.addCleanup(self.service.close)

    def request(self, method, path, data=None, *, body=None, size=None):
        handler = object.__new__(piper_server.make_handler(self.service))
        handler.path = path
        if body is None:
            body = json.dumps(data).encode("utf-8") if data is not None else b""
        handler.headers = {"Content-Length": str(len(body)) if size is None else size}
        handler.rfile = io.BytesIO(body)
        handler.wfile = io.BytesIO()
        response = {"headers": {}}
        handler.send_response = lambda status: response.update(status=status)
        handler.send_header = lambda name, value: response["headers"].update({name: value})
        handler.end_headers = lambda: None
        getattr(handler, "do_" + method)()
        response["body"] = handler.wfile.getvalue()
        self.assertEqual(int(response["headers"]["Content-Length"]), len(response["body"]))
        return response

    def test_import_does_not_load_piper_bind_socket_or_parse_arguments(self):
        with patch.dict(sys.modules, {"piper": None}), patch.object(sys, "argv", ["test", "--invalid"]), \
                patch("http.server.ThreadingHTTPServer") as server:
            importlib.reload(piper_server)
            server.assert_not_called()

    def test_health_and_catalog_do_not_load_any_model(self):
        for path in ("/health", "/voices"):
            response = self.request("GET", path)
            self.assertEqual(response["status"], 200)
            self.assertIsInstance(json.loads(response["body"]), dict)
        self.assertEqual(self.loaded, [])

    def test_old_request_synthesizes_default_language_and_a_valid_wav(self):
        response = self.request("POST", "/synthesize", {"text": "你好", "language": "zh"})
        self.assertEqual(response["status"], 200)
        self.assertEqual(response["headers"]["Content-Type"], "audio/wav")
        with wave.open(io.BytesIO(response["body"]), "rb") as stream:
            self.assertEqual((stream.getframerate(), stream.getnframes()), (22050, 8))
        self.assertEqual(self.loaded, [self.zh.stem])
        self.assertEqual(self.calls, [(self.zh.stem, "你好", {"length_scale": 1.25, "volume": .6})])

    def test_explicit_voice_overrides_language_and_is_really_used(self):
        self.service.synthesize({"text": "Hello", "language": "zh", "voice": self.en.stem})
        self.assertEqual(self.loaded, [self.en.stem])
        self.assertEqual(self.calls[0][0], self.en.stem)

    def test_auto_and_empty_voice_follow_language(self):
        for voice in ("auto", "", None):
            self.service.synthesize({"text": "你好", "language": "zh_CN", "voice": voice})
        self.assertEqual(self.loaded, [self.zh.stem])
        self.assertEqual(len(self.calls), 3)

    def test_speaker_id_is_passed_to_the_selected_model(self):
        model = write_voice(self.models, "en_US-multi-medium", "en", count=2,
                            mapping={"Alice": 0, "Bob": 1})
        self.service.voices()
        self.service.synthesize({"text": "Hello", "voice": model.stem, "speaker_id": 1})
        self.assertEqual(self.calls[0][2]["speaker_id"], 1)
        self.assertEqual(self.calls[0][0], model.stem)

    def test_invalid_speaker_does_not_load_or_synthesize(self):
        for speaker in (-1, 1, True, 0., "0", [], {}):
            with self.subTest(speaker=speaker), self.assertRaisesRegex(ValueError, "speaker_id"):
                self.service.synthesize({"text": "hello", "speaker_id": speaker})
        self.assertEqual(self.loaded, [])

    def test_speed_range_supports_point_four_to_two_times(self):
        for value, expected in ((.5, .5), (2.5, 2.5), (.2, .5), (3., 2.5)):
            self.service.synthesize({"text": "你好", "length_scale": value})
            self.assertEqual(self.calls[-1][2]["length_scale"], expected)

    def test_nonfinite_speed_volume_and_bad_text_are_rejected(self):
        requests = [{"text": "hello", "length_scale": value}
                    for value in (float("nan"), float("inf"), None, [], True)]
        requests.extend(({"text": "hello", "volume": float("nan")}, {"text": ""},
                         {"text": "  "}, {"text": {}}, [], None))
        for request in requests:
            with self.subTest(request=request), self.assertRaises(ValueError):
                self.service.synthesize(request)
        self.assertEqual(self.loaded, [])

    def test_arbitrary_paths_or_unknown_voice_never_fall_back_or_load(self):
        for voice in (str(self.en), "../en_US-amy-medium", "missing", r"C:\temp\voice.onnx"):
            response = self.request("POST", "/synthesize", {"text": "hello", "voice": voice})
            self.assertEqual(response["status"], 400)
        self.assertEqual(self.loaded, [])

    def test_lru_loads_only_on_demand_and_evicts_before_loading_third_model(self):
        third = write_voice(self.models, "en_US-third-medium", "en")
        self.service.voices()
        original_load = self.service._load

        def load(path):
            self.assertLess(len(self.service._loaded), 2)
            return original_load(path)

        self.service._load = load
        for voice in (self.zh.stem, self.en.stem, self.zh.stem, third.stem, self.zh.stem, self.en.stem):
            self.service.synthesize({"text": "hello", "voice": voice})
            self.assertLessEqual(len(self.service._loaded), 2)
        self.assertEqual(self.loaded, [self.zh.stem, self.en.stem, third.stem, self.en.stem])

    def test_changed_model_is_reloaded_and_deleted_model_is_not_used_from_cache(self):
        self.service.synthesize({"text": "hello"})
        self.en.write_bytes(b"replacement-model-with-different-size")
        self.service.synthesize({"text": "hello"})
        self.assertEqual(self.loaded, [self.en.stem, self.en.stem])
        self.en.unlink()
        with self.assertRaisesRegex(ValueError, "unavailable"):
            self.service.synthesize({"text": "hello"})
        self.assertEqual(len(self.calls), 2)

    def test_get_voices_discovers_upload_without_loading_it(self):
        third = write_voice(self.models, "en_US-third-medium", "en")
        payload = json.loads(self.request("GET", "/voices")["body"])
        self.assertIn(third.stem, {voice["id"] for voice in payload["voices"]})
        self.assertEqual(self.loaded, [])

    def test_request_bounds_malformed_json_and_unknown_routes(self):
        for body, size in ((b"{}", "0"), (b"{}", "65537"), (b"{}", "oops"),
                           (b"{", "1"), (b"{}", "3"), (b"[]", "2"), (b"\xff", "1")):
            with self.subTest(body=body, size=size):
                self.assertEqual(self.request("POST", "/synthesize", body=body, size=size)["status"], 400)
        self.assertEqual(self.request("GET", "/unknown")["status"], 404)
        self.assertEqual(self.request("POST", "/unknown", {})["status"], 404)
        self.assertEqual(self.loaded, [])

    def test_model_loading_failure_has_no_silent_voice_substitution(self):
        self.service._load = lambda _: (_ for _ in ()).throw(RuntimeError("private path /model/file"))
        response = self.request("POST", "/synthesize", {"text": "hello", "voice": self.en.stem})
        self.assertEqual(response["status"], 500)
        self.assertNotIn("private path", response["body"].decode())
        self.assertEqual(self.calls, [])

    def test_synthesis_is_serialized_across_request_threads(self):
        active = 0
        peak = 0
        original = FakeVoice.synthesize_wav

        def synthesize(model, text, stream, syn_config):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            try:
                time.sleep(.01)
                original(model, text, stream, syn_config)
            finally:
                active -= 1

        errors = []

        def request():
            try:
                self.service.synthesize({"text": "hello"})
            except Exception as exc:
                errors.append(exc)

        with patch.object(FakeVoice, "synthesize_wav", synthesize):
            threads = [threading.Thread(target=request) for _ in range(4)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(2)
                self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(peak, 1)
        self.assertEqual(self.loaded, [self.en.stem])

    def test_closed_service_releases_cache_and_rejects_later_requests(self):
        self.service.synthesize({"text": "hello"})
        self.service.close()
        self.assertEqual(len(self.service._loaded), 0)
        with self.assertRaisesRegex(ValueError, "closed"):
            self.service.synthesize({"text": "hello"})

    def test_cli_keeps_existing_arguments_and_accepts_repeated_voice_dirs(self):
        args = piper_server.build_parser().parse_args([
            "--zh", str(self.zh), "--en", str(self.en), "--host", "127.0.0.1", "--port", "8180",
            "--voice-dir", "extra1", "--voice-dir", "extra2"])
        self.assertEqual(args.voice_dir, ["extra1", "extra2"])
        self.assertEqual(args.port, 8180)


if __name__ == "__main__":
    unittest.main()
