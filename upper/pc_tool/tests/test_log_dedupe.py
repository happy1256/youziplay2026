"""日志限流：同一消息在窗口期内只放行一次，并标注折叠次数。"""
import logging
import time
import unittest

from core.log import DedupeFilter


def record(message, level=logging.WARNING):
    return logging.LogRecord("guard", level, __file__, 1, message, None, None)


class DedupeFilterTest(unittest.TestCase):
    def test_same_message_is_folded(self):
        flt = DedupeFilter(window=60.0)
        self.assertTrue(flt.filter(record("打开串口失败")))
        for _ in range(4):
            self.assertFalse(flt.filter(record("打开串口失败")))

    def test_fold_count_is_attached_to_next_allowed_record(self):
        flt = DedupeFilter(window=60.0)
        flt.filter(record("摄像头掉线"))
        for _ in range(3):
            flt.filter(record("摄像头掉线"))
        time.sleep(0.01)
        flt.window = 0.0  # 让下一条立即到期
        item = record("摄像头掉线")
        self.assertTrue(flt.filter(item))
        self.assertIn("此前 3 次相同消息已折叠", item.getMessage())

    def test_different_messages_pass_through(self):
        flt = DedupeFilter(window=60.0)
        self.assertTrue(flt.filter(record("A")))
        self.assertTrue(flt.filter(record("B")))

    def test_level_is_part_of_the_key(self):
        flt = DedupeFilter(window=60.0)
        self.assertTrue(flt.filter(record("同一条", logging.INFO)))
        self.assertTrue(flt.filter(record("同一条", logging.WARNING)))


if __name__ == "__main__":
    unittest.main()
