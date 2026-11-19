import sys
import threading
import time
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch
from core.config import Config
from links.gimbal_pca9685 import PcaGimbalLink
from app.services.control import ControlService


class Bus:
    def __init__(self):
        self.writes, self.pulses = [], []
        self.closed = False
        self.fail = False
    def read_byte_data(self, a, r): return 0
    def write_byte_data(self, a, r, v): self.writes.append((r, v))
    def write_i2c_block_data(self, a, r, values):
        if self.fail: raise OSError('injected I2C failure')
        self.pulses.append((r, values))
    def close(self): self.closed = True


class PcaTest(unittest.TestCase):
    def wait_for(self, check):
        limit = time.monotonic() + 2
        while time.monotonic() < limit:
            if check(): return
            time.sleep(.01)
        self.fail('worker timeout')

    def setup_link(self):
        path = Path(__file__).resolve().parents[2] / 'duojikongzhi/config.json'
        if not path.exists() or not (path.parent / 'pan_tilt.py').exists():
            self.skipTest('optional duojikongzhi fixture is not present in this checkout')
        bus = Bus()
        link = PcaGimbalLink(path, Config().gimbal, bus_factory=lambda _: bus)
        fcntl = types.SimpleNamespace(LOCK_EX=2, LOCK_NB=4, flock=lambda *args: None)
        contexts = [patch.dict(sys.modules, {'fcntl': fcntl}),
                    patch('builtins.open', return_value=MagicMock())]
        for context in contexts:
            context.start()
            self.addCleanup(context.stop)
        self.addCleanup(link.stop)
        link.start()
        self.wait_for(lambda: link.state == 'online')
        return link, bus

    def test_startup_does_not_command_motion_and_shutdown_disables_both(self):
        link, bus = self.setup_link()
        time.sleep(.05)
        self.assertEqual(bus.pulses, [])
        self.assertFalse(link.pose()['enable'])
        link.stop()
        self.assertTrue(bus.closed)
        self.assertIn((9, 16), bus.writes)
        self.assertIn((13, 16), bus.writes)

    def test_limits_mapping_and_channel_order(self):
        link, bus = self.setup_link()
        link.set_pose(100, -100)
        self.wait_for(lambda: link.snapshot()['commanded_pan'] == 20)
        self.assertEqual(link.pose(), dict(pan=20, tilt=-20, enable=True))
        self.assertEqual([p[0] for p in bus.pulses[-2:]], [6, 10])
        # Left/up sign mapping: left positive and down negative both map to 70.
        for _, data in bus.pulses[-2:]:
            ticks = data[2] | data[3] << 8
            self.assertAlmostEqual(ticks * 4.88, 1000 + 70/180*1000, delta=2.44)

    def test_invalid_numbers_rejected(self):
        link, _ = self.setup_link()
        for v in (float('nan'), float('inf')):
            with self.assertRaises(ValueError): link.set_pose(v, 0)

    def test_release_does_not_restart_until_new_command(self):
        link, bus = self.setup_link()
        link.set_pose(4, 4)
        self.wait_for(lambda: bool(bus.pulses))
        link.release()
        time.sleep(.05)
        count = len(bus.pulses)
        time.sleep(.05)
        self.assertEqual(len(bus.pulses), count)
        self.assertFalse(link.pose()['enable'])

    def test_io_failure_latches_error_and_drops_commands(self):
        link, bus = self.setup_link()
        bus.fail = True
        link.set_pose(5, 5)
        self.wait_for(lambda: link.state == 'error')
        self.assertFalse(link.set_pose(10, 10))
        self.assertFalse(link.pose()['enable'])
        self.wait_for(lambda: bus.closed)

    def test_control_service_uses_serial_gimbal(self):
        cfg = Config()
        cfg.base_dir = Path(__file__).resolve().parents[1]
        cfg.serial.dry_run = True
        from links.gimbal_serial import GimbalLink
        with patch('links.gimbal_pca9685.PcaGimbalLink', side_effect=AssertionError('PCA used')):
            service = ControlService(cfg)
            self.addCleanup(service.stop)
            service.start_gimbal()
            self.assertIsInstance(service.gimbal, GimbalLink)
            self.wait_for(lambda: service.gimbal.state == 'online')
            self.assertEqual((cfg.gimbal.pan_min, cfg.gimbal.pan_max), (-90, 90))
            service.jog(5, 5)
            self.assertEqual(service.gimbal.pose()['pan'], 5)


if __name__ == '__main__': unittest.main()
