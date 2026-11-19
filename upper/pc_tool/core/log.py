"""日志：轮转文件 + 内存环形缓冲 + 崩溃快照 + 串口原始帧日志 + 重复消息限流。

解决的现象：
1) --windowed 打包后崩溃没有任何输出（stderr 被丢弃），现场只看到"窗口没打开"；
2) 链路/摄像头周期性重试时，同一条 WARNING 每 8~10 秒刷一次，把界面日志冲掉；
   这里按 (级别, 消息) 做 60 秒去重，折叠时在下一行标注"此前 N 次已折叠"。
"""
from __future__ import annotations

import faulthandler
import logging
import sys
import threading
import time
from collections import deque
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Callable, Deque, Dict, List, Optional, Tuple

MEMORY_LIMIT = 200
DEDUPE_WINDOW = 60.0

_ring: Deque[str] = deque(maxlen=MEMORY_LIMIT)
_listeners: List[Callable[[str], None]] = []
_listener_lock = threading.Lock()
_app_logger: Optional[logging.Logger] = None
_serial_logger: Optional[logging.Logger] = None
_log_dir: Optional[Path] = None
_crash_file = None
_configured = False

FILE_FORMAT = "%(asctime)s %(levelname)-7s [%(name)s] %(message)s"
LINE_FORMAT = "%(asctime)s %(levelname)-7s %(message)s"


class DedupeFilter(logging.Filter):
    """同一条消息在窗口期内只放行一次，其余计数折叠。

    解决的现象：串口没插/摄像头掉线时，重试日志每 8~10 秒刷一行，
    10 分钟能刷 60 行，把真正有用的信息淹掉。
    """

    def __init__(self, window: float = DEDUPE_WINDOW, levels=(logging.INFO, logging.WARNING, logging.ERROR)) -> None:
        super().__init__()
        self.window = window
        self.levels = levels
        self._seen: Dict[Tuple[int, str], Tuple[float, int]] = {}
        self._lock = threading.Lock()

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno not in self.levels and record.levelno < logging.INFO:
            return True
        try:
            message = record.getMessage()
        except Exception:
            return True
        key = (record.levelno, message)
        now = time.monotonic()
        with self._lock:
            last, folded = self._seen.get(key, (0.0, 0))
            if last and (now - last) < self.window:
                self._seen[key] = (last, folded + 1)
                return False
            self._seen[key] = (now, 0)
            if folded:
                record.msg = "%s（此前 %d 次相同消息已折叠）" % (message, folded)
                record.args = ()
            if len(self._seen) > 512:
                self._seen = {k: v for k, v in self._seen.items() if now - v[0] < self.window}
        return True


class RingBufferHandler(logging.Handler):
    """把最近 N 条记录留在内存里，供界面日志面板读取。"""

    def emit(self, record: logging.LogRecord) -> None:  # noqa: D102
        try:
            line = self.format(record)
        except Exception:
            return
        _ring.append(line)
        with _listener_lock:
            listeners = list(_listeners)
        for listener in listeners:
            try:
                listener(line)
            except Exception:
                pass


def subscribe(listener: Callable[[str], None]) -> Callable[[], None]:
    """注册一条日志行的回调，返回取消订阅函数。"""
    with _listener_lock:
        _listeners.append(listener)

    def unsubscribe() -> None:
        with _listener_lock:
            if listener in _listeners:
                _listeners.remove(listener)

    return unsubscribe


def recent(limit: int = MEMORY_LIMIT) -> List[str]:
    return list(_ring)[-limit:]


def log_dir() -> Path:
    return _log_dir or Path("logs")


def setup(log_directory: Path, level: int = logging.INFO) -> logging.Logger:
    """幂等初始化；重复调用只更新级别。"""
    global _app_logger, _serial_logger, _log_dir, _crash_file, _configured
    _log_dir = Path(log_directory)
    _log_dir.mkdir(parents=True, exist_ok=True)
    if _configured and _app_logger is not None:
        _app_logger.setLevel(level)
        return _app_logger

    logger = logging.getLogger("guard")
    logger.setLevel(level)
    logger.propagate = False
    formatter = logging.Formatter(FILE_FORMAT)
    dedupe = DedupeFilter()

    file_handler = RotatingFileHandler(
        _log_dir / "app.log", maxBytes=5 * 1024 * 1024, backupCount=5, encoding="utf-8"
    )
    file_handler.setFormatter(formatter)
    file_handler.addFilter(dedupe)
    logger.addHandler(file_handler)

    stream_handler = logging.StreamHandler(sys.stderr)
    stream_handler.setFormatter(formatter)
    stream_handler.addFilter(dedupe)
    logger.addHandler(stream_handler)

    ring_handler = RingBufferHandler()
    ring_handler.setFormatter(logging.Formatter(LINE_FORMAT))
    ring_handler.addFilter(dedupe)
    logger.addHandler(ring_handler)

    serial = logging.getLogger("guard.serial")
    serial.setLevel(logging.DEBUG)
    serial.propagate = False
    serial_handler = RotatingFileHandler(
        _log_dir / "serial.log", maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8"
    )
    serial_handler.setFormatter(formatter)
    serial.addHandler(serial_handler)

    try:
        _crash_file = open(_log_dir / "crash.log", "a", encoding="utf-8")
        faulthandler.enable(file=_crash_file, all_threads=True)
    except Exception:  # 打不开就退化到 stderr，不影响启动
        faulthandler.enable()

    _app_logger = logger
    _serial_logger = serial
    _configured = True
    logger.info("日志已初始化目录=%s", _log_dir)
    return logger


def get_logger(name: str = "guard") -> logging.Logger:
    if _app_logger is None:
        return logging.getLogger(name)
    if name in ("guard", ""):
        return _app_logger
    return logging.getLogger("guard" if name.startswith("guard.") else name)


def serial_logger() -> logging.Logger:
    if _serial_logger is not None:
        return _serial_logger
    return logging.getLogger("guard.serial")


def install_excepthook(logger: Optional[logging.Logger] = None) -> None:
    """未捕获异常写日志，避免窗口化打包后静默退出。"""
    target = logger or get_logger()

    def handle(exc_type, exc_value, exc_tb):
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc_value, exc_tb)
            return
        target.critical("未捕获异常", exc_info=(exc_type, exc_value, exc_tb))

    sys.excepthook = handle

    def thread_hook(args):
        if args.exc_type is SystemExit:
            return
        target.critical(
            "线程 %s 未捕获异常",
            getattr(args.thread, "name", "?"),
            exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
        )

    threading.excepthook = thread_hook
