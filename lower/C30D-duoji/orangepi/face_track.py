#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# ============================================================================
# [已停用 / DEPRECATED]
# 主项目云台控制已统一改用 pc_tool（links/gimbal_serial.py + app/services/control.py，
# 协议 v2 + 握手 + 视觉伺服 + 人脸/刀具仲裁）。本脚本仅为历史参考，不再纳入部署，
# 也不要与 pc_tool 同时占用同一个串口。如需单文件调试可用，但正式运行请用 pc_tool。
# ============================================================================
"""
C30D 两轴舵机云台 · 上位机(香橙派/PC)视觉追踪

工作流程(默认, 新协议 0xAB):
    摄像头 -> 人脸检测 -> 目标框中心(cx,cy)
           -> err_x = cx - CX,  err_y = CY - cy      (Y 轴翻转)
           -> 打包 10 字节像素误差帧 -> 串口 -> STM32
           -> 下位机做像素->角度换算 + 增量式变增益视觉伺服

    上位机不算角度、不做 PID、不知道机械标定。
    换云台/换舵机只需要改下位机宏, 视觉脚本一行都不用动。

兼容模式(--legacy, 旧协议 0xAA):
    仍然在上位机算 pan/tilt 绝对角度并下发, 与旧固件完全一致。

串口协议 (115200 8N1, 均为大端):

  新: 视觉像素误差帧 (10 字节, 默认)
  ---------------------------------------------------------------
  [0] 0xAB   帧头
  [1] ex_H   err_x int16 带符号, 单位像素 = cx - 画面中心X
  [2] ex_L          正数 = 目标在画面右侧
  [3] ey_H   err_y int16 带符号, 单位像素 = 画面中心Y - cy
  [4] ey_L          正数 = 目标在画面下方(已翻转)
  [5] flag   bit0=1 目标有效/锁定   bit1=1 请求回中
  [6] conf   置信度 0~100 (%)
                0   = 未提供, 固件按 100% 处理(向后兼容)
                1~100 = 伺服增量按该比例缩放, 低置信度时慢一点、不猛冲
  [7] rsv    0
  [8] XOR    byte1 ^ byte2 ^ ... ^ byte7
  [9] 0xBB   帧尾

  旧: 绝对角度跟踪帧 (8 字节, --legacy)
  ---------------------------------------------------------------
  [0] 0xAA | [1..2] pan int16 (0.01度) | [3..4] tilt int16 (0.01度)
  [5] flag(bit0 使能 / bit1 回中) | [6] XOR | [7] 0xBB

  上行(只读显示用): 0x55 状态 / 0x56 统计 / 0x58 握手 / 0x59 错误细分

依赖:
    sudo apt install python3-opencv
    pip3 install pyserial

用法:
    python3 face_track.py                        # 默认发 0xAB 误差帧
    python3 face_track.py -p /dev/ttyS1          # 板载 40pin 串口
    python3 face_track.py -c 0 --no-preview      # 无桌面环境
    python3 face_track.py --imgw 320 --fov 60    # 像素/角度标定
    python3 face_track.py --deadzone 12          # 放大死区, 抑制抖动
    python3 face_track.py --pan-sign -1          # 方向不对时翻转
    python3 face_track.py --no-conf              # 置信度恒发 0(等价旧行为)
    python3 face_track.py --legacy               # 退回旧的 0xAA 绝对角度帧
"""

import argparse
import math
import struct
import sys
import threading
import time

import cv2

try:
    import serial
except ImportError:
    print("[ERROR] 缺少 pyserial: pip3 install pyserial")
    sys.exit(1)


# ==================== 协议常量 ====================
HEAD_TRACK = 0xAA       # 旧: 绝对角度帧, 8 字节
HEAD_ERRF = 0xAB        # 新: 视觉像素误差帧, 10 字节
TAIL_BB = 0xBB

FLAG_ENABLE = 0x01      # 0xAA: 使能跟踪 / 0xAB: 目标有效(锁定)
FLAG_CENTER = 0x02      # 0xAA: 回中     / 0xAB: 请求回中

CONF_NONE = 0           # 置信度"未提供", 固件按 100% 处理
CONF_MAX = 100

HEAD_STATUS = 0x55
HEAD_STATS = 0x56
HEAD_HELLO = 0x58
HEAD_ERROR = 0x59

# 0x55 状态位
ST_LINK = 0x01
ST_TRACK_EN = 0x02
ST_AT_LIMIT = 0x04
ST_SELFTEST = 0x08
ST_OPENLOOP = 0x10
ST_LOWVOLT = 0x20
ST_HANDSHAKED = 0x40


# ==================== 云台软限位(仅 --legacy 用) ====================
PAN_MIN, PAN_MAX = -90.0, 90.0
TILT_MIN, TILT_MAX = -45.0, 60.0

# ==================== 默认追踪参数 ====================
PAN_DIR = 1.0           # 画面已镜像时改 -1
TILT_DIR = 1.0          # 与 pan 反相时改 -1

IMG_W_DEF = 320         # 与固件 GIMBAL_VIS_IMG_W 必须一致
FOV_DEF = 60.0          # 与固件 GIMBAL_VIS_FOV_DEG 一致

DEADZONE_PX_DEF = 10    # 像素死区, 与固件 GIMBAL_VIS_DEADZONE_PX 一致
SMOOTH_DEF = 0.5        # 误差指数平滑系数(0=不平滑, 1=完全跟随旧值)
LOST_FRAMES_MAX = 15    # 连续这么多帧没检测到目标 -> 判定丢失

SEND_HZ_DEF = 30.0      # 下行帧频率上限

# 置信度代理: Haar 没有真实分数, 用"检测框相邻帧的跳变幅度"当连续性指标。
# 正常走动每帧跳 10~25px; 误检/换目标会瞬间跳 60~200px。
CONF_JUMP_FREE = 25.0   # 这个幅度以内算 100% 置信
CONF_JUMP_GAIN = 1.2    # 超出部分每 px 扣多少个百分点
CONF_MIN = 5            # 最低不低于 5, 不直接停(停靠 flag.bit0)

# ==================== legacy 模式的 PID 参数 ====================
LEGACY_KP_PAN, LEGACY_KI_PAN, LEGACY_KD_PAN = 6.0, 0.6, 1.2
LEGACY_KP_TILT, LEGACY_KI_TILT, LEGACY_KD_TILT = 5.0, 0.5, 1.0
LEGACY_OUT_LIMIT = 6.0
LEGACY_DEADZONE = 0.06  # 归一化死区


# ==================================================================
# 帧打包
# ==================================================================
def _xor(buf):
    x = 0
    for b in buf:
        x ^= b
    return x & 0xFF


def build_err_frame(err_x, err_y, flag, conf=CONF_NONE):
    """0xAB 视觉像素误差帧, 10 字节

    conf 取值 0~100; 0 表示"未提供", 固件按 100% 处理。
    越界值一律夹到 0~100, 绝不因为一个字节的垃圾值把整帧废掉。
    """
    ex = max(-32768, min(32767, int(round(err_x))))
    ey = max(-32768, min(32767, int(round(err_y))))
    cf = max(0, min(CONF_MAX, int(conf)))
    body = struct.pack('>hhBBB', ex, ey, flag & 0xFF, cf, 0)
    return bytes([HEAD_ERRF]) + body + bytes([_xor(body), TAIL_BB])


def build_track_frame(pan_deg, tilt_deg, flag):
    """0xAA 绝对角度帧, 8 字节(--legacy)"""
    pan = max(-32768, min(32767, int(round(pan_deg * 100.0))))
    tilt = max(-32768, min(32767, int(round(tilt_deg * 100.0))))
    body = struct.pack('>hhB', pan, tilt, flag & 0xFF)
    return bytes([HEAD_TRACK]) + body + bytes([_xor(body), TAIL_BB])


# ==================================================================
# 置信度(连续性代理)
# ==================================================================
def continuity_conf(raw_ex, raw_ey, prev_ex, prev_ey):
    """用相邻两帧检测框的跳变幅度估一个 0~100 的置信度。

    Haar 检测器不输出分数, 直接编一个"置信度"是假的。这里改用
    "轨迹连续性": 正常运动每帧只移动十几像素, 而误检/目标切换会
    瞬间跳到画面另一头。把这个跳变量换算成百分比, 下位机据此
    缩放伺服增量 —— 跳变越大, 这一帧越不该猛跟。
    """
    if prev_ex is None or prev_ey is None:
        return CONF_MAX
    jump = math.hypot(raw_ex - prev_ex, raw_ey - prev_ey)
    if jump <= CONF_JUMP_FREE:
        return CONF_MAX
    c = CONF_MAX - (jump - CONF_JUMP_FREE) * CONF_JUMP_GAIN
    return int(max(CONF_MIN, min(CONF_MAX, c)))


# ==================================================================
# 上行帧解析(只读显示, 不参与控制)
# ==================================================================
def _frame_len(head):
    return {HEAD_STATUS: 16, HEAD_STATS: 12, HEAD_HELLO: 9,
            HEAD_ERROR: 12}.get(head, 0)


class StatusReader(threading.Thread):
    """后台读串口, 每 2 秒打一行状态, 并明确标注"开环"。

    没有编码器/IMU 时固件 0x55 status.bit4 恒为 1, 这里如实显示"开环",
    不会伪装成闭环。
    """

    def __init__(self, ser):
        threading.Thread.__init__(self)
        self.daemon = True
        self.ser = ser
        self.stop_flag = False
        self.buf = bytearray()
        self.n_status = 0
        self.n_stats = 0
        self.n_hello = 0
        self.n_error = 0
        self.last_print = 0.0
        self.last_status = None
        self.n_bad = 0

    def stop(self):
        self.stop_flag = True

    def run(self):
        while not self.stop_flag:
            try:
                data = self.ser.read(64)
            except Exception:
                time.sleep(0.2)
                continue
            if data:
                self._feed(data)
            else:
                time.sleep(0.02)

    def _feed(self, data):
        for b in data:
            if not self.buf:
                if _frame_len(b):
                    self.buf.append(b)
                continue

            self.buf.append(b)
            need = _frame_len(self.buf[0])
            if len(self.buf) < need:
                continue

            f = bytes(self.buf)
            self.buf = bytearray()

            # 帧尾 + XOR 双重校验
            if f[-1] != TAIL_BB:
                self.n_bad += 1
                continue
            if _xor(f[1:-2]) != f[-2]:
                self.n_bad += 1
                continue

            self._handle(f)

    def _handle(self, f):
        head = f[0]
        if head == HEAD_STATUS:
            self.n_status += 1
            self.last_status = f
            # 0x55: [1]seq [2]mode [3..4]pan [5..6]tilt
            #       [7..8]panUS [9..10]tiltUS [11]status [12..13]bat [14]XOR [15]BB
            pan = struct.unpack('>h', f[3:5])[0] * 0.01
            tilt = struct.unpack('>h', f[5:7])[0] * 0.01
            pus = struct.unpack('>H', f[7:9])[0]
            tus = struct.unpack('>H', f[9:11])[0]
            st = f[11]
            bat = struct.unpack('>H', f[12:14])[0]
            now = time.time()
            if now - self.last_print >= 2.0:
                self.last_print = now
                bits = []
                bits.append("LINK" if st & ST_LINK else "NOLINK")
                bits.append("TRACK" if st & ST_TRACK_EN else "IDLE")
                bits.append("LIMIT" if st & ST_AT_LIMIT else "-")
                bits.append("SELFTEST" if st & ST_SELFTEST else "-")
                bits.append("开环" if st & ST_OPENLOOP else "有反馈")
                if st & ST_LOWVOLT:
                    bits.append("欠压")
                print("[STM32] pan=%6.1f tilt=%6.1f  us=%4d/%4d  bat=%dmV  %s"
                      % (pan, tilt, pus, tus, bat, " ".join(bits)))
        elif head == HEAD_STATS:
            self.n_stats += 1
        elif head == HEAD_HELLO:
            self.n_hello += 1
            print("[STM32] 握手: fw=%d.%d proto=%d caps=0x%02X"
                  % (f[1], f[2], f[3], f[4]))
        elif head == HEAD_ERROR:
            self.n_error += 1
            mask = f[1]
            c = struct.unpack('>HHHH', f[2:10])
            names = ['帧头错', 'XOR错', '长度/超时错', '串口错']
            txt = ", ".join("%s=%d" % (names[i], c[i])
                            for i in range(4) if mask & (1 << i))
            print("[STM32] 接收错误: %s" % txt)


# ==================================================================
# legacy 模式用的增量式 PID
# ==================================================================
class PID(object):
    def __init__(self, kp, ki, kd, out_limit):
        self.kp, self.ki, self.kd = kp, ki, kd
        self.out_limit = out_limit
        self.integral = 0.0
        self.last_err = 0.0

    def step(self, err):
        self.integral += err
        self.integral = max(-1.0, min(1.0, self.integral))
        out = (self.kp * err + self.ki * self.integral
               + self.kd * (err - self.last_err))
        self.last_err = err
        return max(-self.out_limit, min(self.out_limit, out))

    def reset(self):
        self.integral = 0.0
        self.last_err = 0.0


def load_cascade():
    path = cv2.data.haarcascades + 'haarcascade_frontalface_default.xml'
    cascade = cv2.CascadeClassifier(path)
    if cascade.empty():
        print("[ERROR] 无法加载 Haar 人脸模型: " + path)
        sys.exit(1)
    return cascade


def parse_args():
    p = argparse.ArgumentParser(
        description='C30D 两轴舵机云台视觉追踪(上位机端)')

    p.add_argument('-p', '--port', default='/dev/ttyUSB0', help='串口设备')
    p.add_argument('-b', '--baud', type=int, default=115200, help='波特率')
    p.add_argument('-c', '--cam', type=int, default=0, help='摄像头编号')
    p.add_argument('--no-preview', action='store_true', help='关闭预览(无桌面)')

    # ---- 新协议: 像素误差帧 ----
    p.add_argument('--legacy', action='store_true',
                   help='改发旧的 0xAA 绝对角度帧(不下发像素误差)')
    p.add_argument('--imgw', type=int, default=IMG_W_DEF,
                   help='送检图像宽度(像素), 必须与固件 GIMBAL_VIS_IMG_W 一致')
    p.add_argument('--imgh', type=int, default=0,
                   help='送检图像高度, 0 = 按 4:3 自动算')
    p.add_argument('--fov', type=float, default=FOV_DEF,
                   help='水平视场角(度), 仅用于打印/校验, 固件里有同名宏')
    p.add_argument('--deg-per-px', type=float, default=0.0,
                   help='直接给 度/像素, 覆盖 --fov/--imgw 的换算结果(仅打印)')
    p.add_argument('--deadzone', type=float, default=DEADZONE_PX_DEF,
                   help='像素死区, 死区内不改目标(默认 %d)' % DEADZONE_PX_DEF)
    p.add_argument('--smooth', type=float, default=SMOOTH_DEF,
                   help='误差指数平滑系数 0~0.95(默认 %.2f)' % SMOOTH_DEF)
    p.add_argument('--rate', type=float, default=SEND_HZ_DEF,
                   help='下行帧频率上限 Hz(默认 %.0f)' % SEND_HZ_DEF)
    p.add_argument('--pan-sign', type=float, default=PAN_DIR,
                   help='水平方向 1/-1(翻转 err_x 符号)')
    p.add_argument('--tilt-sign', type=float, default=TILT_DIR,
                   help='俯仰方向 1/-1(翻转 err_y 符号)')
    p.add_argument('--lost-max', type=int, default=LOST_FRAMES_MAX,
                   help='连续丢帧多少帧判定目标丢失')
    p.add_argument('--no-conf', action='store_true',
                   help='置信度字段恒发 0(未提供), 与旧固件/旧行为完全等价')
    p.add_argument('--conf-fixed', type=int, default=-1,
                   help='置信度固定为某值(1~100), 方便对比实验')
    p.add_argument('--scan', action='store_true',
                   help='丢失目标后小幅扫视找目标(默认不扫, 只保持)')

    return p.parse_args()


def main():
    args = parse_args()

    # ---------- 像素 -> 角度标定(仅用于打印/自检) ----------
    if args.deg_per_px > 0:
        deg_per_px = args.deg_per_px
    else:
        deg_per_px = args.fov / float(args.imgw)
    img_h = args.imgh if args.imgh > 0 else int(args.imgw * 3 // 4)

    # ---------- 串口 ----------
    try:
        ser = serial.Serial(args.port, args.baud, timeout=0.05)
    except Exception as e:
        print("[ERROR] 串口打开失败 %s: %s" % (args.port, e))
        sys.exit(1)

    # ---------- 摄像头 ----------
    cap = cv2.VideoCapture(args.cam)
    if not cap.isOpened():
        print("[ERROR] 摄像头打开失败: %d" % args.cam)
        sys.exit(1)
    cap.set(cv2.CAP_PROP_FRAME_WIDTH, 640)
    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)
    cap.set(cv2.CAP_PROP_FPS, 30)

    cascade = load_cascade()

    # 上行状态显示线程
    reader = StatusReader(ser)
    reader.start()

    # legacy 模式的 PID
    pid_pan = PID(LEGACY_KP_PAN, LEGACY_KI_PAN, LEGACY_KD_PAN, LEGACY_OUT_LIMIT)
    pid_tilt = PID(LEGACY_KP_TILT, LEGACY_KI_TILT, LEGACY_KD_TILT,
                   LEGACY_OUT_LIMIT)
    pan = 0.0
    tilt = 0.0

    # 新协议的平滑误差 + 置信度
    ex_f = 0.0
    ey_f = 0.0
    smoothed = False
    prev_raw_ex = None
    prev_raw_ey = None
    conf = CONF_NONE

    lost = args.lost_max
    scan_t = 0.0            # 丢失后扫视相位
    send_period = 1.0 / max(1.0, args.rate)
    last_send = 0.0

    print("=" * 66)
    print("C30D 云台视觉追踪已启动: %s @ %d" % (args.port, args.baud))
    if args.legacy:
        print("模式: 旧协议 0xAA 绝对角度帧(上位机算角度, 兼容旧固件)")
    else:
        print("模式: 新协议 0xAB 像素误差帧(下位机做伺服)")
        print("像素->角度: %.4f 度/像素  (FOV=%.1f°, 图宽=%dpx)"
              % (deg_per_px, args.fov, args.imgw))
        print("死区 %.0fpx  平滑 %.2f  下发 %.0fHz"
              % (args.deadzone, args.smooth, args.rate))
        if args.no_conf:
            print("置信度: 恒发 0 (未提供, 固件按 100% 处理 = 旧行为)")
        elif args.conf_fixed >= 0:
            print("置信度: 固定 %d" % args.conf_fixed)
        else:
            print("置信度: 用相邻帧跳变幅度估计(连续性代理), 不是真实检测分数")
        print("注意: 无编码器/IMU, 下位机 0x55 的 bit4 恒为 1 = 开环")
    print("按 q 或 ESC 退出")
    print("=" * 66)

    try:
        while True:
            ok, frame = cap.read()
            if not ok:
                time.sleep(0.01)
                continue

            # 缩放到固件约定的图像宽度, 保证像素单位一致
            frame = cv2.resize(frame, (args.imgw, img_h))
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            gray = cv2.equalizeHist(gray)

            faces = cascade.detectMultiScale(
                gray,
                scaleFactor=1.15,
                minNeighbors=5,
                minSize=(max(16, int(args.imgw * 0.08)),
                         max(16, int(img_h * 0.08))),
            )

            cx_img = args.imgw / 2.0
            cy_img = img_h / 2.0

            if len(faces) > 0:
                fx, fy, fw, fh = max(faces, key=lambda r: r[2] * r[3])
                cx = fx + fw / 2.0
                cy = fy + fh / 2.0

                # 原始像素误差; Y 轴翻转: 目标在下方 -> err_y 为正
                raw_ex = (cx - cx_img) * args.pan_sign
                raw_ey = (cy_img - cy) * args.tilt_sign

                # 置信度: 默认用连续性代理, 也可以强制固定/关闭
                if args.no_conf:
                    conf = CONF_NONE
                elif args.conf_fixed >= 0:
                    conf = max(1, min(CONF_MAX, args.conf_fixed))
                else:
                    conf = continuity_conf(raw_ex, raw_ey,
                                           prev_raw_ex, prev_raw_ey)
                prev_raw_ex, prev_raw_ey = raw_ex, raw_ey

                if smoothed:
                    ex_f = args.smooth * ex_f + (1.0 - args.smooth) * raw_ex
                    ey_f = args.smooth * ey_f + (1.0 - args.smooth) * raw_ey
                else:
                    ex_f, ey_f = raw_ex, raw_ey
                    smoothed = True

                lost = 0
                scan_t = 0.0

                cv2.rectangle(frame, (fx, fy), (fx + fw, fy + fh),
                              (0, 255, 0), 2)
                cv2.circle(frame, (int(cx), int(cy)), 4, (0, 0, 255), -1)
                flag = FLAG_ENABLE

            else:
                lost += 1
                flag = 0
                # 丢目标后不要再用旧框算置信度, 否则恢复时会误判成大跳变
                prev_raw_ex = prev_raw_ey = None
                conf = CONF_NONE
                if lost >= args.lost_max:
                    # 目标丢失: 发送 flag=0 的"无目标"帧
                    # 下位机收到后不平移目标角 -> 原地保持, 不抖动
                    smoothed = False
                    pid_pan.reset()
                    pid_tilt.reset()
                    if args.scan:
                        scan_t += 0.02
                        ex_f = 40.0 * math.sin(scan_t * 2.0)
                        ey_f = 0.0
                        flag = FLAG_ENABLE
                        conf = CONF_MAX

            now = time.time()
            if now - last_send < send_period:
                pass
            else:
                last_send = now
                try:
                    if args.legacy:
                        # ---- 旧协议: 上位机自己算绝对角度 ----
                        if flag & FLAG_ENABLE and lost < args.lost_max:
                            nx = ex_f / cx_img
                            ny = -ey_f / cy_img
                            if abs(nx) > LEGACY_DEADZONE:
                                pan += pid_pan.step(nx)
                            else:
                                pid_pan.reset()
                            if abs(ny) > LEGACY_DEADZONE:
                                tilt += pid_tilt.step(ny)
                            else:
                                pid_tilt.reset()
                            pan = max(PAN_MIN, min(PAN_MAX, pan))
                            tilt = max(TILT_MIN, min(TILT_MAX, tilt))
                        ser.write(build_track_frame(pan, tilt, flag))
                    else:
                        # ---- 新协议: 只发像素误差, 下位机做伺服 ----
                        ser.write(build_err_frame(ex_f, ey_f, flag, conf))
                except Exception as e:
                    print("[WARN] 串口写失败: %s" % e)

            if not args.no_preview:
                cv2.line(frame, (int(cx_img), 0), (int(cx_img), img_h),
                         (255, 0, 0), 1)
                cv2.line(frame, (0, int(cy_img)), (args.imgw, int(cy_img)),
                         (255, 0, 0), 1)
                if not args.legacy:
                    dz = int(args.deadzone)
                    cv2.rectangle(frame,
                                  (int(cx_img) - dz, int(cy_img) - dz),
                                  (int(cx_img) + dz, int(cy_img) + dz),
                                  (0, 165, 255), 1)

                if args.legacy:
                    txt = "LEGACY pan %6.1f tilt %6.1f %s" % (
                        pan, tilt, "TRACK" if flag else "LOST")
                else:
                    txt = "ERR x %5.0f y %5.0f px  conf %3d  %s" % (
                        ex_f, ey_f, conf,
                        "TRACK" if flag & FLAG_ENABLE else "LOST")
                cv2.putText(frame, txt, (8, 22),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.55, (0, 255, 255), 2)
                cv2.putText(frame, "OPENLOOP (no encoder/IMU)", (8, img_h - 10),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.45, (0, 200, 255), 1)

                cv2.imshow('C30D Gimbal Vision Tracking', frame)
                key = cv2.waitKey(1) & 0xFF
                if key == 27 or key == ord('q'):
                    break

    except KeyboardInterrupt:
        pass
    finally:
        # 退出前回中: 新协议发 flag.bit1 的回中帧, 旧协议发 FLAG_CENTER
        try:
            for _ in range(3):
                if args.legacy:
                    ser.write(build_track_frame(0.0, 0.0, FLAG_CENTER))
                else:
                    ser.write(build_err_frame(0, 0, FLAG_CENTER, CONF_MAX))
                time.sleep(0.02)
        except Exception:
            pass

        reader.stop()
        time.sleep(0.1)
        try:
            ser.close()
        except Exception:
            pass
        cap.release()
        if not args.no_preview:
            cv2.destroyAllWindows()

        print("统计: 0x55=%d 0x56=%d 0x58=%d 0x59=%d 坏帧=%d"
              % (reader.n_status, reader.n_stats, reader.n_hello,
                 reader.n_error, reader.n_bad))
        print("已退出, 云台已回中")


if __name__ == '__main__':
    main()
