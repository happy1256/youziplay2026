"""链路公共设施：串口抽象、批量落盘的帧日志、统计与状态机。"""
from __future__ import annotations

import queue
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, List, Optional, Protocol

from core.scheduling import set_current_thread_nice

# 从未收发时的哨兵值：float("inf") 会被 json.dumps 成 Infinity，浏览器的 JSON.parse 直接报错
NEVER_SENT = 999.0


class Transport(Protocol):
    """只暴露链路层需要的最小能力，便于用假实现做单元测试。"""

    is_open: bool

    def write(self, data: bytes) -> int: ...
    def read(self, size: int) -> bytes: ...
    def close(self) -> None: ...


class SerialTransport:
    """pyserial 包装；显式设置 8N1 / 无流控 / 写超时，避免继承默认值踩坑。"""

    def __init__(self, port: str, baud: int, read_timeout: float = 0.02, write_timeout: float = 0.05) -> None:
        import serial  # 延迟导入：没装 pyserial 或没插线时也能进界面

        self._serial = serial.Serial()
        self._serial.port = port
        self._serial.baudrate = baud
        self._serial.bytesize = serial.EIGHTBITS
        self._serial.parity = serial.PARITY_NONE
        self._serial.stopbits = serial.STOPBITS_ONE
        self._serial.timeout = read_timeout
        self._serial.write_timeout = write_timeout
        self._serial.xonxoff = False
        self._serial.rtscts = False
        self._serial.open()
        self._serial.reset_input_buffer()

    @property
    def is_open(self) -> bool:
        return bool(self._serial.is_open)

    def write(self, data: bytes) -> int:
        return int(self._serial.write(data))

    def read(self, size: int) -> bytes:
        return self._serial.read(size)

    def close(self) -> None:
        try:
            self._serial.close()
        except Exception:
            pass


class NullTransport:
    """dry-run：不碰硬件，只把写出的字节记下来（无串口也能演示界面与跑测试）。"""

    def __init__(self, name: str = "null") -> None:
        self.name = name
        self.writes: List[bytes] = []
        self.is_open = True

    def write(self, data: bytes) -> int:
        self.writes.append(bytes(data))
        return len(data)

    def read(self, size: int) -> bytes:
        return b""

    def close(self) -> None:
        self.is_open = False


@dataclass
class LinkStats:
    tx_frames: int = 0
    tx_bytes: int = 0
    tx_errors: int = 0
    rx_frames: int = 0
    rx_errors: int = 0
    reconnects: int = 0
    last_tx: float = 0.0
    last_rx: float = 0.0

    def as_dict(self) -> dict:
        return {
            "tx_frames": self.tx_frames,
            "tx_bytes": self.tx_bytes,
            "tx_errors": self.tx_errors,
            "rx_frames": self.rx_frames,
            "rx_errors": self.rx_errors,
            "reconnects": self.reconnects,
            "last_tx": self.last_tx,
            "last_rx": self.last_rx,
        }


class BatchedFrameLog:
    """原始帧落盘。

    旧实现每帧 commit 一次，50Hz 时等于每 20ms 一次 fsync，直接把串口读线程拖死；
    这里改成队列 + 独立 flush 线程，每 1s 或攒够 50 条提交一次。
    """

    def __init__(self, path: Path, flush_interval: float = 1.0, batch: int = 50) -> None:
        self.path = Path(path)
        self.flush_interval = flush_interval
        self.batch = batch
        self._queue: "queue.Queue[tuple]" = queue.Queue(maxsize=20000)
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.dropped = 0
        self._conn: Optional[sqlite3.Connection] = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="frame-log", daemon=True)
        self._thread.start()

    def add(self, direction: str, code: int, payload: bytes) -> None:
        try:
            self._queue.put_nowait(
                (time.time(), direction, int(code), bytes(payload))
            )
        except queue.Full:
            self.dropped += 1

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.path), check_same_thread=False)
        conn.execute("CREATE TABLE IF NOT EXISTS frames(ts REAL,dir TEXT,code INTEGER,hex TEXT)")
        conn.commit()
        return conn

    def _run(self) -> None:
        set_current_thread_nice(6)
        self._conn = self._connect()
        pending: List[tuple] = []
        last_flush = time.monotonic()
        while not self._stop.is_set() or not self._queue.empty() or pending:
            timeout = max(0.02, self.flush_interval - (time.monotonic() - last_flush))
            try:
                pending.append(self._queue.get(timeout=timeout))
            except queue.Empty:
                pass
            while len(pending) < 512:
                try:
                    pending.append(self._queue.get_nowait())
                except queue.Empty:
                    break
            due = (time.monotonic() - last_flush) >= self.flush_interval or len(pending) >= self.batch
            if pending and due:
                self._flush(pending)
                pending = []
                last_flush = time.monotonic()
        if pending:
            self._flush(pending)
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def _flush(self, rows: List[tuple]) -> None:
        if self._conn is None:
            return
        try:
            # Hex encoding belongs to the low-priority logger, never the UART
            # read/write loop.
            encoded = [(ts, direction, code, payload.hex(" ").upper())
                       for ts, direction, code, payload in rows]
            with self._conn:
                self._conn.executemany("INSERT INTO frames VALUES(?,?,?,?)", encoded)
        except Exception:
            self.dropped += len(rows)

    def close(self) -> None:
        self._stop.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=3.0)
        self._thread = None


@dataclass
class LinkCallbacks:
    on_state: Callable[[str], None] = lambda state: None
    on_error: Callable[[str], None] = lambda message: None
    on_frame: Callable[[object], None] = lambda frame: None


@dataclass
class LinkConfig:
    port: str = ""
    baud: int = 115200
    enabled: bool = True
    dry_run: bool = False
    reconnect_min: float = 1.0
    reconnect_max: float = 10.0
    log_path: Optional[Path] = None


def default_transport_factory(port: str, baud: int) -> Transport:
    return SerialTransport(port, baud)


@dataclass
class BaseLink:
    """所有链路的公共生命周期：连接、重连退避、统计、回调。"""

    config: LinkConfig = field(default_factory=LinkConfig)
    callbacks: LinkCallbacks = field(default_factory=LinkCallbacks)
    transport_factory: Callable[[str, int], Transport] = default_transport_factory
    stats: LinkStats = field(default_factory=LinkStats)
    state: str = "idle"
    frame_log: Optional[BatchedFrameLog] = None

    _transport: Optional[Transport] = field(default=None, init=False, repr=False)
    _stop: threading.Event = field(default_factory=threading.Event, init=False, repr=False)
    _thread: Optional[threading.Thread] = field(default=None, init=False, repr=False)
    _lock: threading.RLock = field(default_factory=threading.RLock, init=False, repr=False)
    _ever_connected: bool = field(default=False, init=False, repr=False)

    # ---------- 生命周期 ----------
    def start(self) -> None:
        if not self.config.enabled:
            self._set_state("disabled")
            return
        if self._thread and self._thread.is_alive():
            return
        if self.config.log_path is not None:
            self.frame_log = BatchedFrameLog(self.config.log_path)
            self.frame_log.start()
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name=self.thread_name(), daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._thread = None
        self._close_transport()
        if self.frame_log is not None:
            self.frame_log.close()
            self.frame_log = None
        self._set_state("closed")

    def thread_name(self) -> str:
        return "link-" + (self.config.port or "none").replace("/", "-")

    # ---------- 连接管理 ----------
    def resolve_port(self) -> str:
        """打开串口前最后一步确认端口（子类可改写：按 USB 身份自动挑一个）。"""
        return self.config.port

    def _open_transport(self) -> bool:
        try:
            port = self.resolve_port() or self.config.port
            if port != self.config.port:
                self.callbacks.on_state("port-changed:%s" % port)
                self.config.port = port
            if self.config.dry_run:
                self._transport = NullTransport(self.config.port)
            else:
                self._transport = self.transport_factory(self.config.port, self.config.baud)
            if self._ever_connected:
                self.stats.reconnects += 1
            self._ever_connected = True
            self._set_state("online")
            self.on_connected()
            return True
        except Exception as exc:
            self._transport = None
            self._set_state("offline")
            self.callbacks.on_error("打开串口 %s 失败：%s" % (self.config.port, exc))
            return False

    def _close_transport(self) -> None:
        if self._transport is not None:
            try:
                self._transport.close()
            except Exception:
                pass
            self._transport = None

    def connected(self) -> bool:
        return self._transport is not None and getattr(self._transport, "is_open", True)

    def _run(self) -> None:
        backoff = self.config.reconnect_min
        while not self._stop.is_set():
            if not self.connected():
                if not self._open_transport():
                    self._sleep(backoff)
                    backoff = min(self.config.reconnect_max, backoff * 2)
                    continue
                backoff = self.config.reconnect_min
            try:
                self.io_cycle()
            except Exception as exc:
                self.stats.tx_errors += 1
                self.callbacks.on_error("链路异常：%s" % exc)
                self._close_transport()
                self._set_state("offline")
            self._sleep(self.poll_interval())

    # ---------- 子类钩子 ----------
    def poll_interval(self) -> float:
        return 0.005

    def on_connected(self) -> None:
        """连接（含重连）成功后调用，子类可在此重置解析器。"""

    def io_cycle(self) -> None:  # pragma: no cover - 由子类实现
        raise NotImplementedError

    # ---------- 收发 ----------
    def _sleep(self, seconds: float) -> None:
        self._stop.wait(seconds)

    def _set_state(self, state: str) -> None:
        if state != self.state:
            self.state = state
            self.callbacks.on_state(state)

    def _write(self, payload: bytes, code: int = -1) -> bool:
        transport = self._transport
        if transport is None:
            return False
        try:
            with self._lock:
                written = transport.write(payload)
                if written != len(payload):
                    raise OSError("串口短写：%d/%d 字节" % (written, len(payload)))
            self.stats.tx_frames += 1
            self.stats.tx_bytes += len(payload)
            self.stats.last_tx = time.monotonic()
            if self.frame_log is not None:
                self.frame_log.add("TX", code, payload)
            return True
        except Exception as exc:
            self.stats.tx_errors += 1
            self.callbacks.on_error("串口写失败：%s" % exc)
            self._close_transport()
            self._set_state("offline")
            return False

    def tx_age(self) -> float:
        if not self.stats.last_tx:
            return NEVER_SENT
        return min(NEVER_SENT, max(0.0, time.monotonic() - self.stats.last_tx))

    def rx_age(self) -> float:
        if not self.stats.last_rx:
            return NEVER_SENT
        return min(NEVER_SENT, max(0.0, time.monotonic() - self.stats.last_rx))

    def describe(self) -> str:
        return "%s(%s)" % (self.state, self.config.port or "-")
