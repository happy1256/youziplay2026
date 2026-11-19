"""配置：默认值、旧文件迁移、非法值拦截。"""
import json
import tempfile
import unittest
from pathlib import Path

from core.config import Config, ConfigError


class ConfigTest(unittest.TestCase):
    def test_defaults_are_valid_and_c30d_scaled(self):
        config = Config()
        config.validate()
        self.assertEqual((config.gimbal.pan_min, config.gimbal.pan_max), (-90.0, 90.0))
        self.assertEqual((config.gimbal.tilt_min, config.gimbal.tilt_max), (-30.0, 30.0))
        self.assertFalse(hasattr(config, "i2c_bus"))

    def test_legacy_flat_file_is_migrated(self):
        legacy = {
            "serial_port": "/dev/ttyUSB0",
            "baudrate": 115200,
            "camera_index": 1,
            "camera_width": 1280,
            "camera_height": 720,
            "model_path": "models/w600k_r50.onnx",
            "match_threshold": 0.5,
            "transport": "tcp",
            "i2c_bus": 7,
            "pca9685_address": 64,
            "pan_min": 20.0,
            "pan_max": 160.0,
            "gimbal_enabled": True,
        }
        config = Config.from_dict(legacy)
        self.assertEqual(config.serial.gimbal_port, "/dev/ttyUSB0")
        self.assertEqual(config.camera.index, 1)
        self.assertEqual((config.camera.width, config.camera.height), (1280, 720))
        self.assertAlmostEqual(config.vision.match_threshold, 0.5)
        # PCA9685 的 0~180 度量程绝不能带进 C30D
        self.assertEqual((config.gimbal.pan_min, config.gimbal.pan_max), (-90.0, 90.0))

    def test_missing_keys_are_backfilled(self):
        config = Config.from_dict({"serial": {"gimbal_port": "/dev/ttyACM0"}})
        self.assertEqual(config.serial.gimbal_port, "/dev/ttyACM0")
        self.assertEqual(config.serial.gimbal_baud, 115200)
        self.assertEqual(config.ui.font_size, 13)

    def test_voice_shared_port_is_rejected(self):
        raw = {
            "serial": {
                "gimbal_port": "/dev/ttyUSB0",
                "voice_port": "/dev/ttyUSB0",
                "voice_enabled": True,
                "gimbal_enabled": True,
            }
        }
        with self.assertRaises(ConfigError):
            Config.from_dict(raw)

    def test_serial_heartbeat_must_fit_firmware_timeout(self):
        with self.assertRaises(ConfigError):
            Config.from_dict({'gimbal': {'heartbeat_hz': 1.0}})

    def test_out_of_range_tilt_is_rejected(self):
        with self.assertRaises(ConfigError):
            Config.from_dict({"gimbal": {"tilt_max": 155.0}})

    def test_bad_baud_is_rejected(self):
        with self.assertRaises(ConfigError):
            Config.from_dict({"serial": {"gimbal_baud": 12345}})

    def test_save_and_reload(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            config = Config()
            config.path = path
            config.camera.fps = 30
            config.save()
            reloaded = Config.load(path)
            self.assertEqual(reloaded.camera.fps, 30)
            self.assertEqual(json.loads(path.read_text("utf-8"))["camera"]["fps"], 30)

    def test_missing_file_creates_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sub" / "config.json"
            config = Config.load(path)
            self.assertTrue(path.exists())
            self.assertEqual(config.path, path)

    def test_warnings_do_not_raise(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Config()
            config.path = Path(tmp) / "config.json"
            config.serial.gimbal_port = "/definitely-not-here/ttyACM0"
            warnings = config.warnings()
            self.assertTrue(any("C30D" in item for item in warnings))
            self.assertTrue(any("模型" in item for item in warnings))


if __name__ == "__main__":
    unittest.main()
