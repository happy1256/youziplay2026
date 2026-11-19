#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
C30D 云台固件 上下行协议自检脚本
用法:
    python c30d_selftest.py COM3            # 连真机跑全流程
    python c30d_selftest.py --demo          # 只打印示例帧, 不连串口
"""
import sys
import time
import struct

# ---------------- 下行(上位机 -> 固件) ----------------
HEAD_TRACK = 0xAA
TAIL_TRACK = 0xBB
HEAD_CMD   = 0xC5
TAIL_CMD   = 0x5C

# ---------------- 上行(固件 -> 上位机) ----------------
HEAD_HELLO  = 0x58
HEAD_STATUS = 0x55
HEAD_STATS  = 0x56
HEAD_ERROR  = 0x59
TAIL_5C = 0x5C
TAIL_BB = 0xBB

CAP_STATUS_FRAME  = 0x01
CAP_STATS_FRAME   = 0x02
CAP_TRAJ_PARAM    = 0x04
CAP_DEADZONE      = 0x08
CAP_SKIP_SELFTEST = 0x10
CAPS_ALL = (CAP_STATUS_FRAME | CAP_STATS_FRAME | CAP_TRAJ_PARAM
            | CAP_DEADZONE | CAP_SKIP_SELFTEST)

ST_LINK       = 0x01
ST_TRACK_EN   = 0x02
ST_AT_LIMIT   = 0x04
ST_SELFTEST   = 0x08
ST_OPENLOOP   = 0x10
ST_LOWVOLT    = 0x20
ST_HANDSHAKED = 0x40


def xor_of(buf):
    x = 0
    for b in buf:
        x ^= b
    return x


def track_frame(pan_deg, tilt_deg, enable=True, center=False):
    flag = (1 if enable else 0) | (2 if center else 0)
    body = struct.pack('>hhB', int(round(pan_deg * 100)),
                       int(round(tilt_deg * 100)), flag)
    return bytes([HEAD_TRACK]) + body + bytes([xor_of(body), TAIL_TRACK])


def cmd_frame(cmd, a1=0, a2=0, a3=0):
    body = struct.pack('>Bhhh', cmd, a1, a2, a3)
    return bytes([HEAD_CMD]) + body + bytes([xor_of(body), TAIL_CMD])


def hexs(b):
    return ' '.join('%02X' % x for x in b)


# ---------------- 上行解析 ----------------
class Parser(object):
    def __init__(self):
        self.buf = bytearray()
        self.hello = None
        self.status = []
        self.stats = []
        self.errors = []

    def feed(self, data):
        self.buf.extend(data)
        while True:
            if len(self.buf) < 4:
                return
            head = self.buf[0]
            if head == HEAD_HELLO:
                ln, tail = 9, TAIL_5C
            elif head in (HEAD_STATUS, HEAD_STATS, HEAD_ERROR):
                ln, tail = (16, TAIL_BB) if head == HEAD_STATUS else \
                           ((12, TAIL_BB) if head == HEAD_STATS else (12, TAIL_BB))
            else:
                del self.buf[0]
                continue
            if len(self.buf) < ln:
                return
            f = self.buf[:ln]
            if f[-1] != tail or xor_of(f[1:ln - 2]) != f[ln - 2]:
                del self.buf[0]
                continue
            del self.buf[:ln]
            self._dispatch(f)

    def _dispatch(self, f):
        h = f[0]
        if h == HEAD_HELLO:
            self.hello = dict(maj=f[1], min=f[2], proto=f[3], caps=f[4],
                              mv=(f[5] << 8) | f[6])
        elif h == HEAD_STATUS:
            self.status.append(dict(
                seq=f[1], mode=f[2],
                pan=struct.unpack('>h', f[3:5])[0] / 100.0,
                tilt=struct.unpack('>h', f[5:7])[0] / 100.0,
                pan_us=(f[7] << 8) | f[8],
                tilt_us=(f[9] << 8) | f[10],
                status=f[11], mv=(f[12] << 8) | f[13]))
        elif h == HEAD_STATS:
            self.stats.append(dict(
                uptime=struct.unpack('>I', f[1:5])[0],
                rx_frames=(f[5] << 8) | f[6],
                rx_errors=(f[7] << 8) | f[8],
                status=f[9]))
        elif h == HEAD_ERROR:
            mask = f[1]
            cnt = [struct.unpack('>H', f[2 + 2 * i:4 + 2 * i])[0]
                   for i in range(4)]
            self.errors.append(dict(mask=mask, counts=cnt))


def demo():
    print('=== 下行示例 ===')
    h = cmd_frame(0x10)
    print('握手请求        :', hexs(h))
    print('  手算 XOR      : 0x10^0x00^0x00^0x00^0x00^0x00^0x00 = 0x%02X'
          % xor_of(h[1:8]))
    t = track_frame(12.34, -5.67, enable=True)
    print('跟踪帧(12.34,-5.67):', hexs(t))
    print('  手算 XOR      : 0x%02X' % xor_of(t[1:6]))

    print('\n=== 上行示例(固件回帧) ===')
    hello = bytes([HEAD_HELLO, 0x01, 0x02, 0x02, CAPS_ALL,
                   0x0B, 0xB8])
    hello = hello + bytes([xor_of(hello[1:]), TAIL_5C])
    print('0x58 握手(12.0V):', hexs(hello))
    print('  手算 XOR      : 01^02^02^1F^0B^B8 = 0x%02X'
          % (0x01 ^ 0x02 ^ 0x02 ^ CAPS_ALL ^ 0x0B ^ 0xB8))

    st = bytes([HEAD_STATUS, 0x01, 0x01,
                0, 200,     # pan  2.00 度
                0xFF, 0x9C,  # tilt -1.00 度
                0x05, 0xDC,  # pan_us 1500
                0x05, 0xDC,  # tilt_us 1500
                ST_LINK | ST_OPENLOOP | ST_HANDSHAKED,
                0x0C, 0x1C,  # 3100mV
                0x00])
    st = st[:-1] + bytes([xor_of(st[1:]), TAIL_BB])
    print('0x55 状态       :', hexs(st), '  len =', len(st))

    ss = bytes([HEAD_STATS, 0, 0, 0, 0x0A, 0x00, 0x64, 0x00, 0x02, 0x11, 0x00])
    ss = ss[:-1] + bytes([xor_of(ss[1:]), TAIL_BB])
    print('0x56 统计       :', hexs(ss), '  len =', len(ss))

    se = bytes([HEAD_ERROR, 0x03,
                0x00, 0x00,   # 帧头错 0
                0x00, 0x07,   # XOR错 7
                0x00, 0x01,   # 长度/超时错 1
                0x00, 0x00])  # 串口错 0
    se = se + bytes([xor_of(se[1:]), TAIL_BB])
    print('0x59 错误(mask=3):', hexs(se), '  len =', len(se))


def run(port):
    import serial

    s = serial.Serial(port, 115200, timeout=0.05)
    p = Parser()

    def pump(sec):
        end = time.time() + sec
        while time.time() < end:
            n = s.in_waiting
            if n:
                p.feed(s.read(n))
            else:
                time.sleep(0.01)

    print('[1] 握手: 发 0xC5 cmd=0x10, 期望 50ms 内回 0x58')
    s.write(cmd_frame(0x10))
    pump(0.2)
    if p.hello:
        h = p.hello
        print('    OK 固件 %d.%d 协议 %d 能力 0x%02X 电压 %dmV'
              % (h['maj'], h['min'], h['proto'], h['caps'], h['mv']))
        missing = CAPS_ALL & ~h['caps']
        if missing:
            print('    警告: 上位机期望但固件未声明的能力位 = 0x%02X' % missing)
    else:
        print('    失败: 没有收到 0x58')

    print('[2] 发跟踪帧, 期望 10Hz 0x55 且 status.bit0=1')
    s.write(track_frame(10.0, 5.0, enable=True))
    p.status = []
    pump(1.0)
    n = len(p.status)
    if n:
        st = p.status[-1]
        print('    1s 内收到 %d 帧 0x55 (期望约10帧)' % n)
        print('    status=0x%02X 链路=%d 跟踪=%d 开环=%d 电压=%dmV'
              % (st['status'], st['status'] & ST_LINK,
                 st['status'] & ST_TRACK_EN,
                 st['status'] & ST_OPENLOOP, st['mv']))
        print('    实际输出: pan %.2f 度 (%dus) / tilt %.2f 度 (%dus)'
              % (st['pan'], st['pan_us'], st['tilt'], st['tilt_us']))
    else:
        print('    失败: 没收到 0x55')

    print('[3] 停发 400ms, 期望 status.bit0=0 且角度不跳')
    p.status = []
    pump(0.6)
    if p.status:
        st = p.status[-1]
        print('    链路=%d(期望0) 末帧 pan %.2f 度'
              % (st['status'] & ST_LINK, st['pan']))

    print('[4] 统计帧 1Hz')
    p.stats = []
    pump(1.2)
    if p.stats:
        st = p.stats[-1]
        print('    uptime=%ds rx_frames=%d rx_errors=%d'
              % (st['uptime'], st['rx_frames'], st['rx_errors']))
    else:
        print('    失败: 没收到 0x56')

    print('[5] 轨迹参数 / 死区 / 跳过自检')
    s.write(cmd_frame(0x11, 800, 4000))
    s.write(cmd_frame(0x12, 0, 3))
    s.write(cmd_frame(0x13))
    pump(0.1)
    print('    已下发 cmd=0x11(800us/s, 4000us/s2) 0x12(轴0 死区0.3度) 0x13')

    print('[6] 坏帧测试: XOR 错 / 半包 / 帧内超时')
    bad = bytearray(cmd_frame(0x03))
    bad[-2] ^= 0xFF
    s.write(bytes(bad))
    s.write(cmd_frame(0x10)[:4])          # 半包, 靠 20ms 帧内超时自愈
    pump(0.3)
    p.stats = []
    pump(1.2)
    if p.stats:
        print('    rx_errors=%d (期望 >=2) 累计 0x59 事件 %d 次'
              % (p.stats[-1]['rx_errors'], len(p.errors)))
    print('    半包后仍能握手:', end=' ')
    p.hello = None
    s.write(cmd_frame(0x10))
    pump(0.2)
    print('OK' if p.hello else '失败')

    s.close()


if __name__ == '__main__':
    if len(sys.argv) >= 2 and sys.argv[1] != '--demo':
        run(sys.argv[1])
    else:
        demo()
