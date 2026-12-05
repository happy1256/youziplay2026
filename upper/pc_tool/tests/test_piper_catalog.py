"""Catalog tests use metadata fixtures, never Piper or inference model loading."""
import json
from pathlib import Path
import tempfile
import unittest

from scripts.piper_catalog import VoiceCatalog


def write_voice(root, model_id, language="zh", *, count=1, mapping=None, edit=None):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    model = root / (model_id + ".onnx")
    model.write_bytes(b"fake-inference-model-not-loaded")
    metadata = {
        "audio": {"sample_rate": 22050, "quality": "medium"},
        "num_symbols": 256, "num_speakers": count,
        "phoneme_type": "espeak", "espeak": {"voice": "cmn" if language == "zh" else "en-us"},
        "phoneme_id_map": {"_": [0], "^": [1], "$": [2], "a": [3]},
        "speaker_id_map": {} if mapping is None else mapping,
        "language": {"code": "zh_CN" if language == "zh" else language + "_US",
                     "name_native": "简体中文" if language == "zh" else "English"},
        "dataset": model_id.split("-")[1] if "-" in model_id else model_id,
    }
    if edit:
        edit(metadata)
    model.with_name(model.name + ".json").write_text(json.dumps(metadata), encoding="utf-8")
    return model


class VoiceFilesMixin:
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.models = self.root / "models"
        self.zh = write_voice(self.models, "zh_CN-huayan-medium")
        self.en = write_voice(self.models, "en_US-amy-medium", "en")

    def catalog(self, *extra):
        return VoiceCatalog(self.zh, self.en, extra)


class PiperCatalogTests(VoiceFilesMixin, unittest.TestCase):
    def test_only_real_complete_voices_and_no_paths_are_exposed(self):
        payload = self.catalog().payload()
        self.assertEqual({voice["id"] for voice in payload["voices"]}, {self.zh.stem, self.en.stem})
        self.assertEqual(payload["default_voices"], {"zh": self.zh.stem, "en": self.en.stem})
        chinese = next(voice for voice in payload["voices"] if voice["language"] == "zh")
        self.assertIn("huayan", chinese["name"])
        self.assertEqual(chinese["speakers"], [{"id": 0, "name": "默认"}])
        self.assertNotIn(str(self.root), json.dumps(payload))
        self.assertEqual(self.catalog().health()["voices"], ["zh-huayan", "en-amy"])

    def test_multi_speaker_names_are_from_metadata(self):
        model = write_voice(self.models, "en_US-people-medium", "en", count=3,
                            mapping={"Alice": 0, "Bob": 2})
        voice = self.catalog().select(model.stem)
        self.assertEqual(voice.public()["speakers"], [
            {"id": 0, "name": "Alice"}, {"id": 1, "name": "Speaker 1"}, {"id": 2, "name": "Bob"}])

    def test_models_in_repeated_extra_directories_are_discovered_once(self):
        extra = self.root / "uploaded"
        model = write_voice(extra, "en_US-extra-medium", "en")
        outside = write_voice(self.root / "unlisted", "en_US-unlisted-medium", "en")
        catalog = self.catalog(extra, extra)
        self.assertEqual(len(catalog.payload()["voices"]), 3)
        self.assertEqual(catalog.select(model.stem).model_path, model.resolve())
        with self.assertRaises(ValueError):
            catalog.select(outside.stem)

    def test_missing_empty_and_malformed_files_are_filtered(self):
        (self.models / "orphan.onnx").write_bytes(b"model")
        (self.models / "only-config.onnx.json").write_text("{}", encoding="utf-8")
        malformed = write_voice(self.models, "en_US-broken-medium", "en")
        malformed.with_name(malformed.name + ".json").write_text("{", encoding="utf-8")
        empty = write_voice(self.models, "en_US-empty-medium", "en")
        empty.write_bytes(b"")
        unrelated = write_voice(self.models, "yolo", "en")
        unrelated.with_name(unrelated.name + ".json").write_text('{"task":"detect"}', encoding="utf-8")
        self.assertEqual(len(self.catalog().payload()["voices"]), 2)

    def test_nested_uploaded_piper_voice_is_discovered_but_rvc_is_not(self):
        uploaded = self.root / "音效"
        nested = uploaded / "中文音色" / "完整模型"
        model = write_voice(nested, "zh_CN-upload-medium")
        (nested / "hutao.pth").write_bytes(b"rvc-model")
        (nested / "hutao.index").write_bytes(b"rvc-index")
        catalog = self.catalog(uploaded)
        self.assertEqual(catalog.select(model.stem).model_path, model.resolve())
        self.assertEqual(len(catalog.payload()["voices"]), 3)

    def test_invalid_piper_metadata_is_filtered(self):
        edits = [lambda m: m["audio"].update(sample_rate=0),
                 lambda m: m["audio"].update(sample_rate=True),
                 lambda m: m.update(num_symbols=2),
                 lambda m: m.update(num_speakers=0),
                 lambda m: m.update(phoneme_id_map={"a": [0]}),
                 lambda m: m["phoneme_id_map"].update(a=[True]),
                 lambda m: m["phoneme_id_map"].update(a=[-1]),
                 lambda m: m.update(speaker_id_map={"fake": 1}),
                 lambda m: m.update(espeak={}),
                 lambda m: m.update(phoneme_type="unrelated"),
                 lambda m: m.update(phoneme_type=[])]
        for index, edit in enumerate(edits):
            write_voice(self.models, f"en_US-invalid{index}-medium", "en", edit=edit)
        self.assertEqual(len(self.catalog().payload()["voices"]), 2)

    def test_duplicate_ids_across_directories_are_not_ambiguous_selections(self):
        write_voice(self.models, "en_US-duplicate-medium", "en")
        extra = self.root / "extra"
        write_voice(extra, "en_US-duplicate-medium", "en")
        catalog = self.catalog(extra)
        self.assertEqual(len(catalog.payload()["voices"]), 2)
        with self.assertRaises(ValueError):
            catalog.select("en_US-duplicate-medium")

    def test_default_must_be_valid_and_of_requested_language(self):
        self.zh.with_name(self.zh.name + ".json").unlink()
        with self.assertRaisesRegex(ValueError, "zh default"):
            self.catalog()
        with self.assertRaisesRegex(ValueError, "zh default"):
            VoiceCatalog(self.en, self.en)

    def test_selection_rejects_paths_unknown_ids_and_wrong_types(self):
        catalog = self.catalog()
        for selection in (str(self.en), "../" + self.en.stem, "a/b", r"a\b", "unknown", 1, [], {}):
            with self.subTest(selection=selection), self.assertRaises(ValueError):
                catalog.select(selection)

    def test_auto_uses_language_and_explicit_id_uses_exact_model(self):
        catalog = self.catalog()
        for language in ("zh", "zh_CN", "zh-CN"):
            self.assertEqual(catalog.select("auto", language).id, self.zh.stem)
        self.assertEqual(catalog.select("", "en").id, self.en.stem)
        self.assertEqual(catalog.select(self.en.stem, "zh").id, self.en.stem)
        with self.assertRaises(ValueError):
            catalog.select("auto", "fr")

    def test_removed_or_corrupted_voice_is_not_selected_from_stale_catalog(self):
        catalog = self.catalog()
        self.zh.unlink()
        with self.assertRaisesRegex(ValueError, "unavailable"):
            catalog.select(self.zh.stem)
        self.en.with_name(self.en.name + ".json").write_text("{}", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "unavailable"):
            catalog.select(self.en.stem)

    def test_refresh_discovers_new_voices_and_removes_deleted_pairs(self):
        catalog = self.catalog()
        model = write_voice(self.models, "zh_CN-new-medium")
        catalog.refresh()
        self.assertEqual(len(catalog.payload()["voices"]), 3)
        model.with_name(model.name + ".json").unlink()
        catalog.refresh()
        self.assertEqual(len(catalog.payload()["voices"]), 2)

    def test_symlink_escapes_for_model_and_metadata_are_filtered(self):
        outside = write_voice(self.root / "outside", "en_US-escape-medium", "en")
        linked = self.models / outside.name
        try:
            linked.symlink_to(outside)
        except OSError as exc:
            self.skipTest(f"symlink creation unavailable: {exc}")
        linked.with_name(linked.name + ".json").write_bytes(
            outside.with_name(outside.name + ".json").read_bytes())
        metadata_escape = write_voice(self.models, "en_US-metaescape-medium", "en")
        config = metadata_escape.with_name(metadata_escape.name + ".json")
        config.unlink()
        config.symlink_to(outside.with_name(outside.name + ".json"))
        self.assertEqual(len(self.catalog().payload()["voices"]), 2)

    def test_symlink_default_cannot_expand_allowed_roots(self):
        outside = write_voice(self.root / "outside", "zh_CN-outside-medium")
        self.zh.unlink()
        try:
            self.zh.symlink_to(outside)
        except OSError as exc:
            self.skipTest(f"symlink creation unavailable: {exc}")
        with self.assertRaisesRegex(ValueError, "zh default"):
            self.catalog()


if __name__ == "__main__":
    unittest.main()
