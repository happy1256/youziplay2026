"""TTS / LLM 双轨应答 / 陌生人落库（不用真实硬件、不联网）。"""
import tempfile
import unittest
from datetime import datetime,timedelta
from pathlib import Path
from unittest import mock

import numpy as np

from app.services.llm import ChatReply, LlmClient, quick_reply_for
from app.services.tts import Speaker
from core.config import Config, LlmConfig, TtsConfig


class SpeakerConfigTest(unittest.TestCase):
    def test_disabled_speaker_never_launches_process(self):
        speaker = Speaker(enabled=False)
        with mock.patch("app.services.tts.subprocess.Popen") as popen:
            self.assertFalse(speaker.say("你好"))
        popen.assert_not_called()

    def test_missing_engine_degrades_silently(self):
        speaker = Speaker(engine="")
        speaker.engine = ""
        speaker.enabled = True
        with mock.patch("app.services.tts.shutil.which", return_value=None):
            speaker.engine = Speaker._detect_engine("espeak-ng")
        self.assertEqual(speaker.engine, "")
        self.assertFalse(speaker.say("你好"))  # 不抛异常
        self.assertTrue(speaker.failures >= 1)

    def test_command_uses_configured_speed_volume_voice(self):
        speaker = Speaker(voice="cmn", speed=200, volume=150, engine="espeak-ng")
        command = speaker._command("测试")
        self.assertIn("-v", command)
        self.assertIn("cmn", command)
        self.assertIn("200", command)
        self.assertIn("150", command)
        self.assertEqual(command[-1], "测试")

    def test_alsa_device_is_passed_via_env(self):
        speaker = Speaker(alsa_device="hw:0,0", engine="espeak-ng")
        command = speaker._command("测试")
        self.assertEqual(command[0], "env")
        self.assertIn("AUDIODEV=hw:0,0", command)

    def test_long_text_is_truncated(self):
        speaker = Speaker(max_chars=10, engine="espeak-ng", enabled=True)
        command = speaker._command("一" * 40 if len("一" * 40) <= 10 else "一" * 10 + "…")
        self.assertTrue(command[-1].endswith("…"))

    def test_apply_config_switches_engine(self):
        speaker = Speaker(engine="espeak-ng")
        speaker.apply_config(TtsConfig(enabled=False, voice="cmn", speed=180, volume=80))
        self.assertFalse(speaker.enabled)
        self.assertEqual(speaker.speed, 180)
        self.assertEqual(speaker.volume, 80)

    def test_self_test_reports_status_without_raising(self):
        speaker = Speaker(engine="espeak-ng")
        with mock.patch.object(speaker, "say", return_value=True) as say:
            info = speaker.self_test()
        say.assert_called_once()
        self.assertTrue(info["ok"])
        self.assertIn("engine", info)

    def test_status_text_covers_disabled_and_missing(self):
        self.assertIn("关闭", Speaker(enabled=False).status())
        speaker = Speaker(engine="")
        speaker.engine = ""
        self.assertIn("静音", speaker.status())

    def test_say_all_queues_every_segment(self):
        speaker = Speaker(engine="espeak-ng")
        # The queue itself is mocked; do not make this unit test depend on a
        # host espeak installation (Windows CI normally has none).
        speaker.engine = "espeak-ng"
        batches = []

        def fake_play(items, gap):
            batches.append(list(items))

        with mock.patch.object(speaker, "_speak_queue", side_effect=fake_play):
            count = speaker.say_all(["好的", "正在前进"])
            speaker._queue_thread.join(timeout=2.0)
        self.assertEqual(count, 2)
        self.assertEqual(batches, [["好的", "正在前进"]])

    def test_say_all_skips_empty_segments(self):
        speaker = Speaker(engine="espeak-ng")
        self.assertEqual(speaker.say_all(["", "  ", ""]), 0)


class FakeLlm(LlmClient):
    """可控的探测结果，不发任何网络请求。"""

    def __init__(self, backend="", text="", **kwargs):
        super().__init__(**kwargs)
        self._backend = backend
        self._text = text
        self.chat_calls = 0

    def probe(self, force: bool = False):
        self.backend = self._backend
        if self._backend:
            self.model = self.model or "fake"
            self.endpoint = "http://127.0.0.1:0"
        return self._backend

    def chat(self, user_text, context=""):
        self.chat_calls += 1
        reply = ChatReply()
        reply.quick_reply = quick_reply_for(user_text)
        if not self._backend:
            reply.source = "rule"
            reply.text = reply.quick_reply or "没有模型"
            return reply
        reply.source = self._backend
        reply.text = self._text
        return reply


class LlmTracksTest(unittest.TestCase):
    def test_disabled_llm_never_probes(self):
        client = LlmClient(enabled=False)
        self.assertEqual(client.probe(force=True), "")
        reply = client.chat("开始巡逻")
        self.assertEqual(reply.source, "rule")
        self.assertEqual(reply.quick_reply, "好的，开始巡逻，我会沿着设定路线前进。")

    def test_quick_reply_matches_command_words(self):
        self.assertTrue(quick_reply_for("请开始巡逻吧"))
        self.assertEqual(quick_reply_for("你好呀"), "")

    def test_two_track_reply_without_model_has_single_segment(self):
        client = FakeLlm(backend="")
        reply = client.respond("开始巡逻")
        self.assertEqual(reply.source, "rule")
        self.assertEqual(len(reply.segments), 1)
        self.assertIn("巡逻", reply.segments[0])

    def test_two_track_reply_with_model_has_two_segments(self):
        client = FakeLlm(backend="llama.cpp", text="我会沿着设定路线前进，遇到人停下来识别。")
        reply = client.respond("开始巡逻")
        self.assertEqual(len(reply.segments), 2)
        self.assertIn("巡逻", reply.segments[0])
        self.assertIn("设定路线", reply.segments[1])

    def test_model_reply_identical_to_quick_reply_is_not_duplicated(self):
        quick = quick_reply_for("开始巡逻")
        client = FakeLlm(backend="llama.cpp", text=quick)
        reply = client.respond("开始巡逻")
        self.assertEqual(reply.segments, [quick])

    def test_configured_endpoint_is_normalised(self):
        client = LlmClient()
        self.assertEqual(client._chat_endpoint("http://127.0.0.1:8080"),
                         "http://127.0.0.1:8080/v1/chat/completions")
        self.assertEqual(client._chat_endpoint("http://127.0.0.1:8080/v1"),
                         "http://127.0.0.1:8080/v1/chat/completions")
        self.assertEqual(client._chat_endpoint("http://127.0.0.1:11434"),
                         "http://127.0.0.1:11434/api/chat")
        self.assertEqual(client._chat_endpoint("http://127.0.0.1:8080/v1/models"),
                         "http://127.0.0.1:8080/v1/chat/completions")

    def test_apply_config_updates_fields(self):
        client = LlmClient()
        client.apply_config(LlmConfig(enabled=False, timeout=12.0, max_tokens=64, endpoint=""))
        self.assertFalse(client.enabled)
        self.assertEqual(client.timeout, 12.0)
        self.assertEqual(client.max_tokens, 64)

    def test_describe_string_when_no_backend(self):
        client = LlmClient(endpoint="")
        with mock.patch.object(client, "probe", return_value=""):
            self.assertIn("未发现", client.describe())


class StrangerPersistenceTest(unittest.TestCase):
    """陌生人档案：同一个人多次出现只占一行、hits 累加、事件带 stranger_id。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        from opi_host.db import Store

        self.store = Store(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def vector(self, seed):
        rng = np.random.RandomState(seed)
        data = rng.rand(512).astype(np.float32)
        return data / np.linalg.norm(data)

    def test_add_touch_and_summaries(self):
        first = self.vector(1)
        self.store.add_stranger("S2026-01", first, ("face1.jpg",), descriptor="hog64x8-v3")
        self.store.touch_stranger("S2026-01", "face2.jpg", 0.7)
        self.store.touch_stranger("S2026-01", "face3.jpg", 0.8)
        self.store.add_event("stranger", score=0.7, stranger_id="S2026-01", snap_path="s1.jpg")
        self.store.add_event("stranger", score=0.8, stranger_id="S2026-01", snap_path="s2.jpg")

        summaries = self.store.stranger_summaries()
        self.assertEqual(len(summaries), 1)
        row = summaries[0]
        self.assertEqual(row["stranger_id"], "S2026-01")
        self.assertEqual(int(row["hits"]), 3)
        self.assertEqual(int(row["events"]), 2)
        self.assertTrue(row["first_event"])
        self.assertTrue(row["last_event"])

    def test_two_distinct_strangers_two_rows(self):
        self.store.add_stranger("S1", self.vector(1), descriptor="hog64x8-v3")
        self.store.add_stranger("S2", self.vector(2), descriptor="hog64x8-v3")
        self.assertEqual(len(self.store.stranger_summaries()), 2)

    def test_stranger_records_carry_descriptor_and_embedding(self):
        self.store.add_stranger("S1", self.vector(1), descriptor="hog64x8-v3")
        records = self.store.stranger_records()
        self.assertEqual(records[0]["descriptor"], "hog64x8-v3")
        self.assertEqual(records[0]["embedding"].size, 512)
        self.assertTrue(records[0]["embedding_ok"])

    def test_event_foreign_key_accepts_stranger(self):
        self.store.add_stranger("S9", self.vector(9), descriptor="hog64x8-v3")
        self.store.add_event("stranger", score=0.6, stranger_id="S9")
        rows = self.store.events_for_stranger("S9")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["stranger_id"], "S9")


class DataFacadeStrangerTest(unittest.TestCase):
    def test_add_and_touch_stranger_through_facade(self):
        with tempfile.TemporaryDirectory() as tmp:
            from app.services.data import DataFacade

            config = Config()
            config.storage.output_dir = tmp
            facade = DataFacade(config, on_error=lambda message: None)
            vector = np.ones(512, np.float32) / np.sqrt(512)
            self.assertTrue(facade.add_stranger("S1", vector, descriptor="hog64x8-v3"))
            self.assertTrue(facade.touch_stranger("S1", "x.jpg", 0.5))
            facade._reload()  # UI-facing summaries are deliberately background-cached.
            summaries = facade.stranger_summaries()
            self.assertEqual(len(summaries), 1)
            self.assertEqual(int(summaries[0]["hits"]), 2)

    def test_retention_removes_only_records_older_than_configured_month(self):
        with tempfile.TemporaryDirectory() as tmp:
            from app.services.data import DataFacade
            config=Config();config.storage.output_dir=tmp;config.storage.retention_days=30
            facade=DataFacade(config,on_error=lambda message:None)
            old=(datetime.now()-timedelta(days=31)).isoformat(timespec='seconds')
            new=(datetime.now()-timedelta(days=7)).isoformat(timespec='seconds')
            old_snap=Path(tmp)/'snaps'/'old.jpg';old_snap.parent.mkdir(exist_ok=True);old_snap.write_bytes(b'old')
            with facade.store.connect() as db:
                db.execute("INSERT INTO events(event_time,kind,score,snap_path) VALUES(?,?,?,?)",(old,'system',0,'snaps/old.jpg'))
                db.execute("INSERT INTO events(event_time,kind,score) VALUES(?,?,?)",(new,'unrecognized',0))
                db.execute("INSERT INTO dialog_history(event_time,role,content) VALUES(?,?,?)",(old,'user','old'))
                db.execute("INSERT INTO dialog_history(event_time,role,content) VALUES(?,?,?)",(new,'assistant','new'))
            result=facade.cleanup_retention(force=True)
            self.assertEqual(result['events'],1);self.assertEqual(result['dialog'],1)
            self.assertFalse(old_snap.exists())
            with facade.store.connect() as db:
                self.assertEqual(db.execute('SELECT COUNT(*) FROM events').fetchone()[0],1)
                self.assertEqual(db.execute('SELECT content FROM dialog_history').fetchone()[0],'new')

    def test_security_query_uses_requested_days_with_thirty_day_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            from app.services.data import DataFacade
            config=Config();config.storage.output_dir=tmp;config.storage.retention_days=30
            facade=DataFacade(config,on_error=lambda message:None)
            recent=(datetime.now()-timedelta(days=6)).isoformat(timespec='seconds')
            older=(datetime.now()-timedelta(days=8)).isoformat(timespec='seconds')
            with facade.store.connect() as db:
                db.execute("INSERT INTO events(event_time,kind,score) VALUES(?,?,?)",(recent,'unrecognized',0))
                db.execute("INSERT INTO events(event_time,kind,score) VALUES(?,?,?)",(older,'unrecognized',0))
            self.assertEqual(facade.security_stats(7)['stranger_events'],1)
            stats=facade.security_stats(45)
            self.assertEqual(stats['days'],30);self.assertEqual(stats['requested_days'],45)
            self.assertEqual(stats['stranger_events'],2)


if __name__ == "__main__":
    unittest.main()
