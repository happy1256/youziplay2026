#ifndef __GIMBAL_H
#define __GIMBAL_H

#include "sys.h"
#include "timer.h"

/*======================= 轴定义 =======================
   PC6 -> TIM8_CH1 : 水平轴 (GIMBAL_AXIS_UP, 保留旧枚举名)
   PB14 -> TIM8_CH2N : 俯仰轴 (GIMBAL_AXIS_DOWN, 保留旧枚举名)
======================================================*/
#define GIMBAL_AXIS_UP        0
#define GIMBAL_AXIS_DOWN      1
#define GIMBAL_AXIS_NUM       2

/* Display angles use 90 degrees for the 1500us neutral point.
 * Wire protocol v2 and internal control retain signed offsets from neutral.
 * Change the two HOME values within the limits to configure the reset origin.
 * The hold phase accepts handshake but no movement.
 */
#define GIMBAL_NEUTRAL_DEG     90.0f
#define GIMBAL_HOME_PAN_DEG    90.0f
#define GIMBAL_HOME_TILT_DEG   90.0f
#define GIMBAL_HOME_HOLD_MS    1000U
u8 Gimbal_Home_Active(void);

/*======================= 机械/电气默认参数 =======================*/
/* 每度脉宽: 标准舵机 1000us/90度 = 11.11us/度。
   换机械/换舵机后可在线改, 见 cmd=0x14, 不必再改代码重烧。 */
#define GIMBAL_US_PER_DEG     11.11f    /* 默认值, 每轴可独立覆盖          */
#define GIMBAL_US_PER_DEG_MIN  3.0f
#define GIMBAL_US_PER_DEG_MAX  30.0f

#define GIMBAL_UP_MIN_DEG     (-40.0f)  /* 上半轴(pan)左右软限位 ±40度      */
#define GIMBAL_UP_MAX_DEG     ( 40.0f)
#define GIMBAL_DOWN_MIN_DEG   (-30.0f)
#define GIMBAL_DOWN_MAX_DEG   ( 30.0f)

/*======================= 连续旋转舵机(360度)支持 =======================
   1 = 舵机是连续旋转型: 脉宽表示"速度", 1500us=停, 偏离越多转越快。
       固件无角度反馈, 用软件积分估算角度; 到目标角/进入死区立即回
       1500us 停转。适合 MG996R 360 度版本, 解决"识别到后一直转不停"。
   0 = 普通位置舵机(原有逻辑: 角度直接映射脉宽并保持)。
   换回位置舵机时把它改成 0 重新编译即可。
======================================================================*/
#ifndef GIMBAL_SERVO_CONTINUOUS
#define GIMBAL_SERVO_CONTINUOUS   1
#endif
#define GIMBAL_CONT_SPAN_US       100    /* Pan physical PWM cap; calibrate before increasing. */
#define GIMBAL_CONT_TILT_SPAN_US   40    /* Tilt physical PWM cap; calibrate before increasing. */
#define GIMBAL_CONT_PAN_MIN_POS_US  0    /* Per-direction anti-stall floors; 0 preserves current pan behavior. */
#define GIMBAL_CONT_PAN_MIN_NEG_US  0
#define GIMBAL_CONT_TILT_MIN_POS_US 4    /* Initial pitch floor, still requires physical calibration. */
#define GIMBAL_CONT_TILT_MIN_NEG_US 4
#define GIMBAL_VIS_PWM_STEP_US      2     /* At 100Hz; neutral/STOP bypasses the ramp. */
#define GIMBAL_VIS_REVERSE_MS      20U   /* One PWM period at neutral before a real loaded reversal. */
#define GIMBAL_VIS_REVERSE_MIN_US   3    /* Ignore sign noise while either side is already near neutral. */
#define GIMBAL_CONT_MAX_DEG_S     18.0f  /* 满速角速度, 度/秒             */
#define GIMBAL_CONT_KP            10.0f  /* 角度误差(度) -> 角速度(度/秒) */
#define GIMBAL_CONT_ACC_DEG_S2     40.0f  /* Non-visual open-loop acceleration cap. */
#define GIMBAL_SEARCH_PAN_SPAN_DEG  40.0f
#define GIMBAL_SEARCH_TILT_SPAN_DEG 30.0f
#define GIMBAL_SEARCH_PAN_DEG_S      5.0f
#define GIMBAL_SEARCH_TILT_DEG_S     3.0f
#define GIMBAL_SEARCH_ACC_DEG_S2    20.0f
#define GIMBAL_SEARCH_RESUME_MS    1500U

/*======================= 连续舵机视觉微步 =======================
 * 实测连续舵机存在约45~50us的非线性启动门槛，不能再把PID输出线性映射
 * 为速度。PID决定是否动作，1.24根据最新预测误差把原1.22调度频率
 * 分级到1~3倍。每步按正常任务调度输出一个50Hz周期，随后至少一个
 * 中位周期；最新曝光最多授权三步，近中心、反向或失效即撤销余量。
 *
 * 四个方向默认全部为0（未标定即禁止动作）。通过0x18在RAM内逐方向
 * 配置，复位后自动回到0，避免错误标定在上电时造成突然运动。
 * slot: 0=pan+, 1=pan-, 2=tilt+, 3=tilt-。
 * ===============================================================*/
#define GIMBAL_MICROSTEP_ENABLE             1
#define GIMBAL_MICRO_PAN_POS_US             0
#define GIMBAL_MICRO_PAN_NEG_US             0
#define GIMBAL_MICRO_TILT_POS_US            0
#define GIMBAL_MICRO_TILT_NEG_US            0
#define GIMBAL_MICRO_PULSE_MAX_US          60
#define GIMBAL_MICRO_STEP_MAX_CDEG        200
#define GIMBAL_MICRO_PREDICT_MS            80U
#define GIMBAL_MICRO_NEAR_DEG               1.0f
#define GIMBAL_MICRO_MID_DEG                2.0f
#define GIMBAL_MICRO_NEAR_FRAME_GAP         3U
#define GIMBAL_MICRO_MID_FRAME_GAP          2U
#define GIMBAL_MICRO_FAR_FRAME_GAP          1U
#define GIMBAL_MICRO_MAX_CONSECUTIVE        4U

#define GIMBAL_SLEW_US        200       /* 每10ms最多改变多少us(安全网)   */
#define GIMBAL_FB_TIMEOUT_MS  300       /* 反馈超时后放弃闭环              */

/*======================= 链路与失效保护 =======================*/
#define GIMBAL_LINK_TIMEOUT_MS    300   /* 300ms 无合法帧判定失联(角度保持) */
#define GIMBAL_FAILSAFE_MS        3000  /* Position servo only: lost link return delay. */
#define GIMBAL_FAILSAFE_DEG_S     20.0f /* Position servo return speed. Continuous servo holds neutral. */
#define GIMBAL_RX_INFRAME_MS      20    /* 帧内超时: 20ms 未收满即复位       */

/*======================= 轨迹规划默认参数 =======================
   梯形速度曲线: 加速段 -> 匀速段 -> 减速段
   单位统一用 us/s、us/s^2, 与 0x11 下发单位一致, 换舵机也不失真
   1333us/s 约等于 120度/s, 13333us/s^2 约等于 1200度/s^2
================================================================*/
#define GIMBAL_TRAJ_VEL_DEF_US    1333.0f
#define GIMBAL_TRAJ_ACC_DEF_US   13333.0f
#define GIMBAL_TRAJ_VEL_MIN_US     100.0f
#define GIMBAL_TRAJ_VEL_MAX_US    7000.0f
#define GIMBAL_TRAJ_ACC_MIN_US   1000.0f
#define GIMBAL_TRAJ_ACC_MAX_US  90000.0f

/*======================= 角度死区 =======================*/
#define GIMBAL_DEADZONE_DEF       0.2f  /* 默认死区 0.2度, 消除舵机嗡嗡声  */
#define GIMBAL_DEADZONE_MAX      10.0f

/*======================= 调试口(SWD)引脚保护 =======================
   PA13 = SWDIO, PA14 = SWCLK, 烧录/调试全靠这两根。
   ★ 任何代码都不得把 PA13/PA14 配成普通 GPIO 或复用功能 ★
      - 一旦复用, 下载器就再也连不上, 只能按住复位键救砖。
      - 本工程已核对: timer.c(PC6/PB14)、usartx.c(PD8/PD9)、
        voltage.c(PB0/PA8) 均不涉及 PA13/PA14;
        motor.c、oled.c、encoder.c、LED.C、usb_bsp.c 未编入本工程。
      - 如果以后要把这些文件加回来, 先确认它们用的是 PE13/PE14 或
        PB 口, 不是 PA13/PA14。
   下面这个宏只是"防呆": 若有人定义了 GPIO_SWD_CONFLICT 就编译报错。
===================================================================*/
#ifdef GPIO_SWD_CONFLICT
#error "PA13/PA14 是 SWD 调试口, 不得复用为 GPIO, 否则无法烧录!"
#endif

/*======================= 联调开关 =======================*/
/* GIMBAL_BOOT_DEMO: 上电自动扫幅自检
   写成 0 是刻意的 —— 自检会让两个舵机在复位后立刻启动, 启动浪涌把
   电源轨拉低, ST-LINK 就会报 "USB communication error" /
   "Flash Download failed", 下载直接失败。调试期一律关掉;
   要用扫幅验证接线时, 改用上位机发 cmd=0x04 (0xC5 帧), 不需要复位。 */
#define GIMBAL_BOOT_DEMO       0        /* 1: 上电自动扫幅自检(会干扰下载)  */
#define GIMBAL_SELFTEST_DELAY_MS 3000   /* 上电后先在中位静置, 等电源稳定   */
                                        /* 期间舵机不动, 可安全下载/调试    */
#define GIMBAL_DEBUG_PRINT     0        /* 1: 1Hz ASCII 调试行(占用带宽)  */

/*======================= 工作模式 =======================*/
#define GIMBAL_MODE_STOP       0        /* 冻结输出                       */
#define GIMBAL_MODE_TRACK      1        /* 跟踪(串口下发角度)             */
#define GIMBAL_MODE_MANUAL     2        /* 手动直接给脉宽/角度            */
#define GIMBAL_MODE_SWEEP      3        /* 自动扫幅(自检/找中位)          */
#define GIMBAL_MODE_SEARCH     4

/*================= 协议一: 跟踪帧(上位机 -> C30D) =================
   帧长8字节, 字节级保持不变:
   [0] 0xAA   帧头
   [1] up_H   上半轴角度 int16 大端, 单位0.01度
   [2] up_L
   [3] dn_H   下半轴角度 int16 大端, 单位0.01度
   [4] dn_L
   [5] flag   bit0=1 使能跟踪, bit1=1 回中
   [6] XOR    校验 = byte1^byte2^byte3^byte4^byte5
   [7] 0xBB   帧尾
==================================================================*/
#define GIMBAL_FRAME_HEAD        0xAA
#define GIMBAL_FRAME_TAIL        0xBB
#define GIMBAL_FRAME_LEN         8

#define GIMBAL_FLAG_ENABLE       0x01
#define GIMBAL_FLAG_CENTER       0x02

/*=========== 协议二: 视觉误差帧(上位机 -> C30D, 本次新增) ===========
   帧长10字节, 与 0xAA 绝对角度帧并存, 帧头 0xAB:
   [0] 0xAB   帧头
   [1] ex_H   err_x int16 大端, 单位像素, 带符号 = cx - 画面中心X
   [2] ex_L          正数 = 目标在画面右侧
   [3] ey_H   err_y int16 大端, 单位像素, 带符号 = 画面中心Y - cy
   [4] ey_L          注意 Y 已翻转, 正数 = 目标在画面上方
   [5] flag   bit0=1 目标有效(锁定), bit1=1 请求回中
   [6] conf   目标置信度 0~100 (%)
                0 = 上位机没提供 -> 固件按 100% 处理(等价旧行为)
                1~100 = 伺服增量按该比例缩放, 低置信度时不猛冲
                例: 100 完全信任; 50 只走一半; 1 几乎不动但仍在跟
   [7] rsv    保留, 固定 0
   [8] XOR    校验 = byte1 ^ byte2 ^ ... ^ byte7
   [9] 0xBB   帧尾

   说明: 1) 视觉端只发"像素误差", 角度换算和伺服全在下位机做,
            上位机不需要知道机械标定, 换云台不用改视觉脚本。
         2) conf 是可选增强: 老脚本恒填 0 照样工作(按 100% 处理),
            所以协议向后兼容, 不会因为这一字节让旧上位机失效。
         3) 收到 0xAA 绝对角度帧会立即关闭 0xAB 视觉伺服, 两者互斥,
            后到者生效, 不会互相拉扯。
         4) 重同步: 按帧头对应的固定长度收满并校验；仅在完整候选帧
            失败时向前滑动一字节。载荷里的 0xAA/0xAB/0xC5 不会切断好帧。
            新字节到达前与任务周期内均检查20ms半包超时。
==================================================================*/
#define GIMBAL_ERRF_FRAME_HEAD   0xAB
#define GIMBAL_ERRF_FRAME_TAIL   0xBB
#define GIMBAL_ERRF_FRAME_LEN    10

#define GIMBAL_ERRF_FLAG_VALID   0x01
#define GIMBAL_ERRF_FLAG_CENTER  0x02

/* 置信度: 0 表示"未提供", 按 100% 处理; 有效区间 1~100 */
#define GIMBAL_ERRF_CONF_NONE    0
#define GIMBAL_ERRF_CONF_MAX     100

/*================= 视觉速度PID参数 ==================
   每份新图像误差只计算一次: rate = Kp*e + Ki*integral(e) + Kd*de/dt。
   对有符号误差作微分, 误差下降时D项提供阻尼; 再积分rate得到目标角。
   含积分抗饱和、角速度/角加速度限制和3度规划超前限制。
   视觉误差构成外部闭环; PWM舵机本身仍无真实角度反馈。
==============================================================*/
#define GIMBAL_VIS_FOV_X_DEG      60.0f   /* Horizontal FOV; replace with measured value. */
#define GIMBAL_VIS_FOV_Y_DEG      45.0f   /* Vertical FOV; replace with measured value. */
#define GIMBAL_VIS_IMG_W          320.0f  /* Virtual error width sent by the host. */
#define GIMBAL_VIS_IMG_H          240.0f  /* Virtual error height sent by the host. */

/* Pixel -> angle is calibrated independently for the two axes. */
#define GIMBAL_VIS_DEG_PER_PX_X   (GIMBAL_VIS_FOV_X_DEG / GIMBAL_VIS_IMG_W)
#define GIMBAL_VIS_DEG_PER_PX_Y   (GIMBAL_VIS_FOV_Y_DEG / GIMBAL_VIS_IMG_H)

#define GIMBAL_VIS_KP_BASE        1.10f
#define GIMBAL_VIS_KI_BASE        0.00f
#define GIMBAL_VIS_KD_BASE        0.025f
#define GIMBAL_VIS_I_LIMIT        20.0f
#define GIMBAL_VIS_ACC_DEG_S2     40.0f
#define GIMBAL_VIS_JERK_DEG_S3   180.0f
#define GIMBAL_VIS_LEAD_DEG        3.0f

#define GIMBAL_VIS_ERR_LPF_ALPHA  0.55f
#define GIMBAL_VIS_SPD_LPF_ALPHA  0.20f
#define GIMBAL_VIS_SPD_MAX        2000.0f /* 像素速度限幅, 防止差分炸掉       */

#define GIMBAL_VIS_STOP_DEG         0.25f /* Enter neutral only after both raw/filter are this close. */
#define GIMBAL_VIS_START_DEG        0.40f /* Schmitt restart threshold prevents center hunting. */
#define GIMBAL_VIS_STOP_SPEED_DEG_S 0.35f /* Do not stop while a face is still crossing center. */
#define GIMBAL_VIS_NEAR_DEG         2.0f
#define GIMBAL_VIS_FAR_DEG          8.0f
#define GIMBAL_VIS_NEAR_MAX_DEG_S   5.0f
#define GIMBAL_VIS_MAX_DEG_S      18.0f

#define GIMBAL_VIS_SIGN_UP        ( 1.0f) /* err_x -> 上半轴(pan) 方向, -1 取反 */
#define GIMBAL_VIS_SIGN_DOWN      ( 1.0f) /* err_y -> 下半轴(tilt) 方向, -1 取反 */

#define GIMBAL_VIS_VALID_TIMEOUT_MS 250   /* Expired visual velocity returns to neutral. */

#define GIMBAL_RX_FRAME_MAX       10      /* 三种下行帧最长长度(0xAA/0xC5/0xAB) */

/*================= 协议三: 调试/标定帧(上位机 -> C30D) =================
   帧长10字节, 字节级保持不变:
   [0] 0xC5   帧头
   [1] cmd    命令字
   [2] a1_H   int16 大端 参数1
   [3] a1_L
   [4] a2_H   int16 大端 参数2
   [5] a2_L
   [6] a3_H   int16 大端 参数3
   [7] a3_L
   [8] XOR    校验 = byte1 ^ byte2 ^ ... ^ byte7
   [9] 0x5C   帧尾

   ---- 已有命令字, 语义不变 ----
   0x01 手动脉宽    a1=上半us      a2=下半us
   0x02 手动角度    a1=上半角*100  a2=下半角*100
   0x03 回中        -
   0x04 扫幅测试    a1=周期ms(>=500)  a2=幅度us
   0x05 中位微调    a1=轴(0/1)     a2=相对当前中位的偏移us
   0x06 PID使能     a1=轴          a2=1开/0关
   0x07 设Kp        a1=轴          a2=Kp*100
   0x08 设Ki        a1=轴          a2=Ki*100
   0x09 设Kd        a1=轴          a2=Kd*100
   0x0A 设输出限幅  a1=轴          a2=限幅us
   0x0B 设方向      a1=轴          a2=+1或-1
   0x0C 外部反馈    a1=上半角*100  a2=下半角*100
   0x0D 冻结输出    -
   0x0E 恢复跟踪    -
   0x0F 恢复默认    -              (回中 + 关PID + 方向/每度脉宽复位)

   ---- 本次新增命令字 ----
   0x10 握手请求    -              -> 立即回 0x58 版本帧
   0x11 轨迹参数    a1=最大速度us/s  a2=最大加速度us/s^2  (caps.bit2)
   0x12 角度死区    a1=轴           a2=死区*0.1度        (caps.bit3)
   0x13 跳过自检    -                                   (caps.bit4)
   0x14 每度脉宽    a1=轴(0/1, 2=两轴一起)  a2=us/度*100
                    例: 标准舵机 11.11us/度 -> a2=1111
========================================================================*/
#define GIMBAL_CMD_FRAME_HEAD    0xC5
#define GIMBAL_CMD_FRAME_TAIL    0x5C
#define GIMBAL_CMD_FRAME_LEN     10

#define GIMBAL_CMD_HANDSHAKE     0x10
#define GIMBAL_CMD_TRAJ_PARAM    0x11
#define GIMBAL_CMD_DEADZONE      0x12
#define GIMBAL_CMD_SKIP_SELFTEST 0x13
#define GIMBAL_CMD_SET_US_PER_DEG 0x14
#define GIMBAL_CMD_VIS_PID        0x15 /* axis,param(0=P/1=I/2=D),value*1000 */
#define GIMBAL_CMD_SEARCH         0x16 /* a1=1 enable/0 disable */
#define GIMBAL_CMD_CALIBRATION_PULSE 0x17 /* STOP only: axis, neutral offset +/-20us, 20..150ms */
#define GIMBAL_CMD_MICROSTEP_CONFIG  0x18 /* slot(0..3), offset_us(0..60), estimated step*0.01deg */

/*======================= 0x55 状态位 =======================
   bit0 链路在线(300ms 内有合法下行帧)
   bit1 跟踪使能(最近一帧 flag.bit0=1)
   bit2 到达软限位(任一轴)
   bit3 上电自检运行中(扫幅)
   bit4 开环(当前无编码器/IMU, 恒为1, 上位机据此不显示闭环)
   bit5 电池欠压(<11.0V)
   bit6 已完成握手(收到过 cmd=0x10)
   bit7 保留, 恒为0
============================================================*/
#define GIMBAL_ST_LINK           0x01
#define GIMBAL_ST_TRACK_EN       0x02
#define GIMBAL_ST_AT_LIMIT       0x04
#define GIMBAL_ST_SELFTEST       0x08
#define GIMBAL_ST_OPENLOOP       0x10
#define GIMBAL_ST_LOWVOLT        0x20
#define GIMBAL_ST_HANDSHAKED     0x40
#define GIMBAL_ST_HOME_HOLD      0x80

/*======================= 单轴控制对象 =======================*/
typedef struct
{
	/* ---- 机械标定, 可在线修改 ---- */
	int    center_us;    /* 中位脉宽(us)                       */
	int    min_us;       /* 机械下限(us)                       */
	int    max_us;       /* 机械上限(us)                       */
	s8     dir;          /* 方向: +1 正向, -1 反向             */
	float  us_per_deg;   /* 每度脉宽(us/度), cmd=0x14 可改      */
	float  deg_min;      /* 角度软限位下限(度)                 */
	float  deg_max;      /* 角度软限位上限(度)                 */
    float  home_deg;     /* Configured origin, relative to center_us. */

	/* ---- PID (位置式, 输入输出单位均为度/us) ---- */
	u8     pid_en;       /* 1: 闭环, 0: 开环角度直接映射脉宽   */
	float  kp,ki,kd;
	float  i_limit;      /* 积分限幅, 单位: 累计误差(度)       */
	float  out_limit;    /* 输出限幅, 单位: us                 */
	float  integral;     /* 积分累计                           */
	float  err_last;     /* 上次误差                           */

	/* ---- 轨迹规划(梯形速度曲线), 单位 us ---- */
	float  cmd_deg;      /* 上位机下发的目标角度(度)           */
	float  traj_deg;     /* 规划器输出角度(度), 实际执行目标   */
	float  traj_us;      /* 规划器输出对应的脉宽偏移(us)       */
	float  vel_us;       /* 当前规划速度(us/s)                 */
	float  max_vel_us;   /* 最大速度(us/s)                     */
	float  max_acc_us;   /* 最大加速度(us/s^2)                 */
	float  deadzone;     /* 角度死区(度)                       */

	/* ---- 运行状态 ---- */
	float  feedback;     /* 反馈角度(度), 由外部写入           */
	u32    fb_tick;      /* 最近一次反馈时间(ms)               */
	int    manual_us;    /* 手动模式目标脉宽(us)               */
	int    ccr;          /* 当前实际写入的CCR(us)              */
	u8     at_limit;     /* 1: 当前已顶到软限位                 */
}GimbalAxis;

/* Servo observation: all angles and velocities below describe commands or
 * the PWM/planner estimate. Three-wire PWM servos provide no position,
 * current, temperature, connection or stall readback to this MCU.
 */
#define GIMBAL_OBS_VIS_VALID      0x01
#define GIMBAL_OBS_ANGLE_SENSOR   0x02
#define GIMBAL_OBS_CURRENT_SENSOR 0x04
#define GIMBAL_OBS_TEMP_SENSOR    0x08
#define GIMBAL_OBS_LIMIT_C6       0x10
#define GIMBAL_OBS_LIMIT_TILT     0x20
#define GIMBAL_OBS_LIMIT_C8       GIMBAL_OBS_LIMIT_TILT /* Legacy axis-1 flag name. */
#define GIMBAL_OBS_HOME_HOLD      0x40
#define GIMBAL_OBS_SEARCH         0x80

typedef struct
{
    s16 cmd_cdeg,plan_cdeg,estimate_cdeg;
    u16 pwm_us;
    s16 plan_dps10,error_px;
    u16 kp100,ki100,kd100;
    s16 min_cdeg,max_cdeg;
}GimbalAxisObservation;

typedef struct
{
    u8 flags,confidence,mode,status;
    u16 visual_age_ms,battery_mv,rx_frames,rx_errors;
    GimbalAxisObservation axis[GIMBAL_AXIS_NUM];
}GimbalObservation;

void Gimbal_Get_Observation(GimbalObservation *out);
void Gimbal_Search_Enable(u8 enabled);
void Gimbal_Vis_Set_PID(u8 axis,u8 parameter,float value);
void Gimbal_Microstep_Set_Config(u8 slot,u16 pulse_us,u16 step_cdeg);

/*======================= 对外变量/接口 =======================*/
extern GimbalAxis g_axis[GIMBAL_AXIS_NUM];
extern volatile u8 g_link_online;      /* 1: 链路在线            */
extern volatile u8 g_track_enable;     /* 1: 跟踪使能            */
extern volatile u8 g_gimbal_mode;      /* 当前工作模式           */
extern volatile u8 g_handshaked;       /* 1: 已完成握手          */
extern volatile u8 g_selftest_active;  /* 1: 上电自检进行中      */

void Gimbal_Init(void);
void Gimbal_Task(void *pvParameters);
#if GIMBAL_DEBUG_PRINT
void Gimbal_Debug_Task(void *pvParameters);
#endif

/* 模式与目标 */
void Gimbal_Set_Mode(u8 mode);
void Gimbal_Set_Target(u8 axis,float deg);     /* 跟踪模式: 目标角度    */
void Gimbal_Set_Manual_Us(u8 axis,int us);     /* 手动模式: 直接给脉宽  */
void Gimbal_Set_Manual_Deg(u8 axis,float deg); /* 手动模式: 给角度      */
void Gimbal_Center(void);                      /* 两轴回中              */

/* 标定 */
void Gimbal_Set_Trim(u8 axis,int offset_us);   /* 中位微调              */
void Gimbal_Set_Dir(u8 axis,s8 dir);           /* 方向取反              */
void Gimbal_Set_Us_Per_Deg(u8 axis,float v);   /* 每度脉宽, 轴=2 表示两轴 */

/* PID 整定 */
void Gimbal_PID_Enable(u8 axis,u8 en);
void Gimbal_PID_Set_Kp(u8 axis,float kp);
void Gimbal_PID_Set_Ki(u8 axis,float ki);
void Gimbal_PID_Set_Kd(u8 axis,float kd);
void Gimbal_PID_Set_Out_Limit(u8 axis,float us);
void Gimbal_Set_Feedback(u8 axis,float deg);   /* 外部写入反馈角度      */

/* 轨迹与死区(0xC5 cmd=0x11 / 0x12) */
void Gimbal_Set_Traj(float max_vel_us,float max_acc_us);
void Gimbal_Set_Deadzone(u8 axis,float deg);
void Gimbal_Skip_Selftest(void);               /* cmd=0x13              */

/* 只读状态, 供 0x55/0x56 组帧使用 */
float Gimbal_Get_Actual_Deg(u8 axis);          /* 由当前CCR反算角度     */
u8    Gimbal_Get_Status_Bits(void);

/* 串口 */
void Gimbal_Parse_Byte(u8 data);
void Gimbal_Rx_Timeout_Check(void);            /* 帧内超时, 100Hz 调用  */

/* 视觉误差帧(0xAB) + 增量式视觉伺服 */
void  Gimbal_Vis_Reset(void);                  /* 清视觉伺服内部状态     */
u8    Gimbal_Vis_Valid(void);                  /* 1: 当前有可用误差帧    */
u8    Gimbal_Vis_Conf(void);                   /* 最近一帧置信度 0~100   */
void  Gimbal_Vis_Get_PID(u8 axis,float *kp,float *ki,float *kd);
s16   Gimbal_Vis_Err_Px(u8 axis);              /* 最近一帧误差(像素)     */
float Gimbal_Vis_Err_Deg(u8 axis);             /* 误差折算角度(度)       */

#endif
