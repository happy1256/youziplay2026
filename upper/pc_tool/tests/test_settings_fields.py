"""设置页字段表校验：每个可编辑项都必须真的存在于 Config 里，且默认值能通过校验。

这一条防止"设置页写了 vision.foo，但 core/config.py 里没有 foo"这种静默错位。
"""
import unittest

from core.config import Config

try:
    from app.ui import settings
except Exception as exc:  # pragma: no cover - 无 tkinter 环境
    settings = None
    _IMPORT_ERROR = str(exc)
else:
    _IMPORT_ERROR = ""


@unittest.skipIf(settings is None, "需要 tkinter（%s）" % _IMPORT_ERROR)
class SettingsFieldsTest(unittest.TestCase):
    def test_every_field_exists_on_config(self):
        config = Config()
        missing = []
        for _group, items in settings.FIELDS:
            for section, field, _label, _kind in items:
                if not hasattr(config, section):
                    missing.append("%s.%s（无此 section）" % (section, field))
                    continue
                if not hasattr(getattr(config, section), field):
                    missing.append("%s.%s" % (section, field))
        self.assertEqual(missing, [], "设置页字段在后端不存在：%s" % missing)

    def test_field_kinds_match_config_types(self):
        config = Config()
        problems = []
        for _group, items in settings.FIELDS:
            for section, field, _label, kind in items:
                value = getattr(getattr(config, section), field)
                if kind is int and not isinstance(value, int):
                    problems.append("%s.%s 期望 int，实际 %r" % (section, field, value))
                if kind is float and not isinstance(value, float):
                    problems.append("%s.%s 期望 float，实际 %r" % (section, field, value))
                if kind is bool and not isinstance(value, bool):
                    problems.append("%s.%s 期望 bool，实际 %r" % (section, field, value))
        self.assertEqual(problems, [])

    def test_default_config_validates(self):
        """默认值本身必须过 validate()：否则"恢复默认"会把程序弄崩。"""
        Config().validate()

    def test_required_grouped_items_present(self):
        """需求里点名的配置项必须都能在设置页编辑。"""
        present = set()
        for _group, items in settings.FIELDS:
            for section, field, _label, _kind in items:
                present.add((section, field))
        required = {
            ("vision", "embed_backend"),
            ("vision", "fallback_threshold"),
            ("vision", "match_threshold"),
            ("vision", "match_margin"),
            ("vision", "profile_min_neighbors"),
            ("vision", "profile_scale_factor"),
            ("vision", "profile_min_face_size"),
            ("vision", "profile_clahe"),
            ("vision", "profile_tracker"),
            ("vision", "nms_threshold"),
            ("vision", "stranger_threshold"),
            ("serial", "gimbal_port"),
            ("gimbal", "enabled"),
            ("gimbal", "pan_sign"),
            ("llm", "enabled"),
            ("llm", "endpoint"),
            ("llm", "model"),
            ("llm", "system_prompt"),
            ("llm", "timeout"),
            ("llm", "max_tokens"),
            ("llm", "vad_silence_ms"),
            ("llm", "auto_think"),
            ("tts", "enabled"),
            ("tts", "engine"),
            ("tts", "voice"),
            ("tts", "speed"),
            ("tts", "volume"),
        }
        self.assertEqual(sorted(required - present), [], "设置页缺少必需项")

    def test_no_duplicate_fields(self):
        seen = {}
        duplicates = []
        for _group, items in settings.FIELDS:
            for section, field, _label, _kind in items:
                key = (section, field)
                if key in seen:
                    duplicates.append("%s.%s" % key)
                seen[key] = True
        self.assertEqual(duplicates, [], "设置页重复字段：%s" % duplicates)


if __name__ == "__main__":
    unittest.main()
