#include "system.h"
#include "cam_comm.h"
#include "micro_rate.h"

/*================= 云台全局对象 =================*/
/* [0]=PC6/TIM8_CH1 水平轴   [1]=PB14/TIM8_CH2N 俯仰轴(互补输出) */
GimbalAxis g_axis[GIMBAL_AXIS_NUM];
volatile u8 g_link_online    = 0;    /* 1: 链路在线              */
volatile u8 g_track_enable   = 0;    /* 1: 跟踪使能              */
volatile u8 g_gimbal_mode    = GIMBAL_MODE_TRACK;
volatile u8 g_handshaked     = 0;    /* 1: 已完成握手            */
volatile u8 g_selftest_active= 0;    /* 1: 扫幅自检进行中        */

/*================= 时间基准 =================
   直接用 FreeRTOS 的 1ms 硬件节拍(configTICK_RATE_HZ = 1000),
   由 SysTick 中断维护, 不受 100Hz 任务被抢占的影响。
   所有时间比较都用无符号减法, 天然支持 49 天回绕。
=============================================*/
#define GIMBAL_NOW_MS()      getSysTickCnt()

static volatile u8 s_hold_request = 0; /* ISR requests, control task applies. */
static u32 s_home_tick = 0;
static u8 s_search_enabled = 0;
static s8 s_search_direction = -1;
static u8 s_search_row = 0,s_search_tilt_phase = 1;
static u32 s_search_last_target = 0;

u8 Gimbal_Home_Active(void)
{
    return (GIMBAL_NOW_MS() - s_home_tick < GIMBAL_HOME_HOLD_MS) ? 1 : 0;
}
static volatile u32 s_last_frame_ms = 0;   /* 最近一次合法帧时间 */
static u8           s_boot_selftest = 0;   /* 1: 上电自检未被打断 */

/*================= 扫幅测试参数 =================*/
static u32 g_sweep_tick   = 0;
static u16 g_sweep_period = 3000;   /* 一个完整来回的周期(ms) */
static int g_sweep_amp    = 250;    /* 相对中位的摆幅(us)     */

/*================= 串口收包状态机 =================*/
static u8  rx_buf[GIMBAL_RX_FRAME_MAX];
static volatile u8  rx_cnt  = 0;
static volatile u32 rx_last_ms = 0;     /* 最近一次收到字节的时间 */


/*================= 视觉误差帧(0xAB) + 增量式视觉伺服状态 =================
   ISR 里只做"存误差 + 置标志", 所有浮点运算留给 100Hz 的 Gimbal_Task,
   避免在中断里跑 expf 拉长中断响应时间。
=======================================================================*/
static volatile u8  s_vis_mode   = 0;   /* 1: 目标角由 0xAB 视觉伺服接管   */
static volatile u8  s_vis_valid  = 0;   /* 1: 最近一帧 flag.bit0=1         */
static volatile u8  s_vis_resume = 1;   /* 1: 目标恢复/首次, 滤波器重起算  */
static volatile u8  s_vis_seq    = 0;   /* 每收到一帧有效误差 +1           */
static volatile s16 s_vis_err_px[GIMBAL_AXIS_NUM];  /* 最近一帧误差(像素) */
static volatile u8  s_vis_conf   = GIMBAL_ERRF_CONF_MAX;  /* 0~100, 缺省满信 */
static volatile u32 s_vis_rx_ms  = 0;   /* 最近一帧 0xAB 的时间(只管视觉)  */

/* 0xAB latest-value mailbox. USART3 overwrites this slot; the 100Hz task
 * consumes one coherent snapshot. No historical visual error is queued. */
static volatile s16 s_vis_mb_err_px[GIMBAL_AXIS_NUM];
static volatile u8  s_vis_mb_conf = GIMBAL_ERRF_CONF_MAX;
static volatile u8  s_vis_mb_flag = 0;
static volatile u8  s_vis_mb_pending = 0;
static volatile u8  s_vis_center_pending = 0;
static volatile u32 s_vis_mb_rx_ms = 0;

static u8    s_vis_seq_seen = 0;        /* 任务侧已处理到的帧序号          */
static u32   s_vis_frame_ms = 0;        /* 任务侧上一帧时间(差分分母)      */
static float s_vis_err_lp[GIMBAL_AXIS_NUM];       /* 低通后误差(像素)      */
static float s_vis_err_lp_last[GIMBAL_AXIS_NUM];  /* 上次低通值(差分用)    */
static float s_vis_px_spd[GIMBAL_AXIS_NUM];       /* 像素速度(像素/秒)     */
static float s_vis_kp_eff[GIMBAL_AXIS_NUM];
static float s_vis_kd_eff[GIMBAL_AXIS_NUM];
static float s_vis_ki_eff[GIMBAL_AXIS_NUM];
static float s_vis_integral[GIMBAL_AXIS_NUM];
static float s_vis_rate[GIMBAL_AXIS_NUM];
static float s_vis_accel[GIMBAL_AXIS_NUM];
static float s_vis_err_deg[GIMBAL_AXIS_NUM];
static float s_vis_err_speed_deg_s[GIMBAL_AXIS_NUM];
static u8 s_vis_axis_active[GIMBAL_AXIS_NUM];
static u32 s_vis_reverse_tick[GIMBAL_AXIS_NUM];
static u8 s_vis_reversing[GIMBAL_AXIS_NUM];
static u8 s_pulse_active=0;
static u32 s_pulse_tick=0;
static u16 s_pulse_duration=0;
static float s_vis_kp_set[GIMBAL_AXIS_NUM] = {GIMBAL_VIS_KP_BASE,GIMBAL_VIS_KP_BASE};
static float s_vis_ki_set[GIMBAL_AXIS_NUM] = {GIMBAL_VIS_KI_BASE,GIMBAL_VIS_KI_BASE};
static float s_vis_kd_set[GIMBAL_AXIS_NUM] = {GIMBAL_VIS_KD_BASE,GIMBAL_VIS_KD_BASE};

/* Frame-gated microstep state.  CCR preload means ARMED->PULSE queues the
 * offset for the following TIM8 update.  PULSE->NEUTRAL then queues neutral
 * while that one offset period is physically active. */
#define GIMBAL_MICRO_IDLE     0
#define GIMBAL_MICRO_ARMED    1
#define GIMBAL_MICRO_PULSE    2
#define GIMBAL_MICRO_NEUTRAL  3
#define GIMBAL_MICRO_WAIT     4
static u8 s_micro_state[GIMBAL_AXIS_NUM];
static s8 s_micro_dir[GIMBAL_AXIS_NUM];
static u8 s_micro_authorized_seq[GIMBAL_AXIS_NUM];
static int s_micro_pwm[GIMBAL_AXIS_NUM];
static MicroRate s_micro_rate[GIMBAL_AXIS_NUM];
static u8 s_micro_sample_seq[GIMBAL_AXIS_NUM];
static float s_micro_sample_sent_deg[GIMBAL_AXIS_NUM];
static u32 s_micro_epoch_seen=0;
static volatile u8 s_micro_abort_request=0;
/* Direction index 0=negative logical error, 1=positive logical error. */
static volatile u16 s_micro_pulse_us[GIMBAL_AXIS_NUM][2] = {
    {GIMBAL_MICRO_PAN_NEG_US,GIMBAL_MICRO_PAN_POS_US},
    {GIMBAL_MICRO_TILT_NEG_US,GIMBAL_MICRO_TILT_POS_US}
};
static volatile u16 s_micro_step_cdeg[GIMBAL_AXIS_NUM][2] = {{0,0},{0,0}};

/* 视觉伺服状态复位, 定义在后面; Init/Set_Mode/Center 都要用, 先声明 */
void Gimbal_Vis_Reset(void);

/*================= 上行节拍分频 =================*/
static u8 s_tx_div = 0;

/**************************************************************************
函数功能：浮点/整数限幅
**************************************************************************/
static float Gimbal_Limitf(float v,float lo,float hi)
{
	if(v < lo) return lo;
	if(v > hi) return hi;
	return v;
}

static int Gimbal_Limiti(int v,int lo,int hi)
{
	if(v < lo) return lo;
	if(v > hi) return hi;
	return v;
}

static void Gimbal_Microstep_Reset_State(void)
{
    u8 i;
    u8 seq=s_vis_seq;
    s_micro_epoch_seen=Servo_PWM_Epoch();
    for(i=0;i<GIMBAL_AXIS_NUM;i++)
    {
        s_micro_state[i]=GIMBAL_MICRO_IDLE;
        s_micro_dir[i]=0;
        s_micro_authorized_seq[i]=seq;
        MicroRate_Abort(&s_micro_rate[i],seq,s_micro_epoch_seen);
        s_micro_sample_seq[i]=seq;
        s_micro_sample_sent_deg[i]=0.0f;
        s_micro_pwm[i]=g_axis[i].center_us;
    }
    s_micro_abort_request=0;
}

/**************************************************************************
函数功能：角度转脉宽(未夹紧), 已按方向取反
说明    ：每度脉宽取单轴参数 us_per_deg, 换舵机后可在线改
**************************************************************************/
static int Gimbal_Deg_To_Us_Raw(const GimbalAxis *a,float deg)
{
    float offset = a->dir * deg * a->us_per_deg;
    return a->center_us + (int)((offset >= 0.0f) ? offset + 0.5f : offset - 0.5f);
}

static int Gimbal_Deg_To_Us(const GimbalAxis *a,float deg)
{
	return Gimbal_Limiti(Gimbal_Deg_To_Us_Raw(a,deg),a->min_us,a->max_us);
}

/**************************************************************************
函数功能：脉宽转角度, 与 Gimbal_Deg_To_Us 互逆
**************************************************************************/
static float Gimbal_Us_To_Deg(const GimbalAxis *a,int us)
{
	return (float)(us - a->center_us) * (float)a->dir / a->us_per_deg;
}

/**************************************************************************
函数功能：估算当前实际角度
说明    ：位置舵机由脉宽反算; 连续旋转舵机没有反馈, 用速度积分(traj_deg)
          作为角度估计, 避免把"速度脉宽"误当成"角度脉宽"。
**************************************************************************/
static float Gimbal_Estimate_Deg(const GimbalAxis *a)
{
#if GIMBAL_SERVO_CONTINUOUS
	return a->traj_deg;
#else
	return Gimbal_Us_To_Deg(a,a->ccr);
#endif
}

/**************************************************************************
函数功能：设置上位机目标角度, 带角度软限位
说明    ：int16 解析后必须经过这里夹紧才进 PID/轨迹规划
**************************************************************************/

/* Freeze both the requested target and planner at the last output pulse.
 * Merely clearing track_enable does not stop a trajectory already in flight.
 */
static void Gimbal_Hold_Current(void)
{
    u8 i;
    for(i = 0;i < GIMBAL_AXIS_NUM;i++)
    {
        GimbalAxis *a = &g_axis[i];
        float deg = Gimbal_Estimate_Deg(a);
        a->cmd_deg = deg;
        a->traj_deg = deg;
        a->traj_us = deg * a->us_per_deg;
#if GIMBAL_SERVO_CONTINUOUS
        a->manual_us = a->center_us;   /* 连续旋转: 1500us 才是停转 */
#else
        a->manual_us = a->ccr;
#endif
        a->vel_us = 0.0f;
        a->integral = 0.0f;
        a->err_last = 0.0f;
    }
}

static void Gimbal_Apply_Target(GimbalAxis *a,float deg)
{
	a->cmd_deg = Gimbal_Limitf(deg,a->deg_min,a->deg_max);
}

/**************************************************************************
函数功能：单轴初始化
**************************************************************************/
static void Gimbal_Axis_Init(GimbalAxis *a,int center,int min_us,int max_us,
                             float deg_min,float deg_max)
{
	a->center_us  = center;
	a->min_us     = min_us;
	a->max_us     = max_us;
	a->dir        = 1;
	a->us_per_deg = GIMBAL_US_PER_DEG;
	a->deg_min    = deg_min;
	a->deg_max    = deg_max;

	a->pid_en     = 0;       /* 无编码器: 默认开环, 角度直接映射脉宽 */
	a->kp         = GIMBAL_US_PER_DEG;
	a->ki         = 0.0f;
	a->kd         = 0.0f;
	a->i_limit    = 30.0f;
	a->out_limit  = 400.0f;

	a->integral   = 0.0f;
	a->err_last   = 0.0f;

	a->cmd_deg    = 0.0f;
	a->traj_deg   = 0.0f;
	a->traj_us    = 0.0f;
	a->vel_us     = 0.0f;
	a->max_vel_us = GIMBAL_TRAJ_VEL_DEF_US;
	a->max_acc_us = GIMBAL_TRAJ_ACC_DEF_US;
	a->deadzone   = GIMBAL_DEADZONE_DEF;

	a->feedback   = 0.0f;
	a->fb_tick    = 0;
	a->manual_us  = center;
	a->ccr        = center;
	a->at_limit   = 0;
}

/**************************************************************************
函数功能：云台初始化
**************************************************************************/
void Gimbal_Init(void)
{
    u8 i;
    const float home[GIMBAL_AXIS_NUM] = {GIMBAL_HOME_PAN_DEG,GIMBAL_HOME_TILT_DEG};
    s_home_tick = GIMBAL_NOW_MS();
	/* 上半轴: PC6 -> TIM8_CH1 */
	Gimbal_Axis_Init(&g_axis[GIMBAL_AXIS_UP  ],SERVO_INIT,SERVO_PWM_MIN,SERVO_PWM_MAX,
	                 GIMBAL_UP_MIN_DEG  ,GIMBAL_UP_MAX_DEG);
	/* 俯仰轴: PB14 -> TIM8_CH2N */
	Gimbal_Axis_Init(&g_axis[GIMBAL_AXIS_DOWN],SERVO_INIT,SERVO_PWM_MIN,SERVO_PWM_MAX,
	                 GIMBAL_DOWN_MIN_DEG,GIMBAL_DOWN_MAX_DEG);

    for(i = 0;i < GIMBAL_AXIS_NUM;i++)
    {
        GimbalAxis *a = &g_axis[i];
        a->home_deg = Gimbal_Limitf(home[i]-GIMBAL_NEUTRAL_DEG,a->deg_min,a->deg_max);
        s_vis_kp_set[i]=GIMBAL_VIS_KP_BASE;
        s_vis_ki_set[i]=GIMBAL_VIS_KI_BASE;
        s_vis_kd_set[i]=GIMBAL_VIS_KD_BASE;
        a->cmd_deg = a->traj_deg = a->home_deg;
        a->traj_us = a->home_deg * a->us_per_deg;
        a->ccr = a->manual_us = Gimbal_Deg_To_Us(a,a->home_deg);
    }
	Servo_PWM1 = g_axis[GIMBAL_AXIS_UP  ].ccr;
	Servo_PWM2 = g_axis[GIMBAL_AXIS_DOWN].ccr;

	g_link_online     = 0;
	g_track_enable    = 0;
	g_handshaked      = 0;
	s_last_frame_ms   = GIMBAL_NOW_MS();

	rx_cnt     = 0;
	rx_last_ms = 0;

	s_vis_mode      = 0;
	s_vis_valid     = 0;
	s_vis_seq       = 0;
	s_vis_seq_seen  = 0;
	Gimbal_Vis_Reset();

	g_sweep_tick   = GIMBAL_NOW_MS();
	g_sweep_period = 3000;
	g_sweep_amp    = 250;

	s_tx_div = 0;
    s_hold_request = 0;
    s_search_enabled=0;
    s_pulse_active=0;
    s_search_last_target=GIMBAL_NOW_MS();

#if GIMBAL_BOOT_DEMO
	/* 上电自检: 两轴反相扫幅, 确认 C6/B14 两路接线与方向。
	   收到首个合法下行帧或 cmd=0x13 就中止并回中 */
	g_gimbal_mode    = GIMBAL_MODE_SWEEP;
	g_selftest_active= 1;
	s_boot_selftest  = 1;
#else
	g_gimbal_mode    = GIMBAL_MODE_STOP;
	g_selftest_active= 0;
	s_boot_selftest  = 0;
    Servo_Output_Enable(0);
#endif
}

/**************************************************************************
函数功能：切换工作模式
说明    ：重复设置同一模式直接返回, 避免打断积分
**************************************************************************/
void Gimbal_Set_Mode(u8 mode)
{
	u8 i;

	if(mode > GIMBAL_MODE_SEARCH) return;
	if(mode == GIMBAL_MODE_STOP)
	{
		/* Stop dominates even boot hold and repeated disables. */
		s_search_enabled=0;g_track_enable=0;
		s_vis_mode=0;s_vis_valid=0;s_hold_request=0;
		s_pulse_active=0;
		Servo_Output_Enable(0);
#if GIMBAL_SERVO_CONTINUOUS
        for(i=0;i<GIMBAL_AXIS_NUM;i++) g_axis[i].ccr=g_axis[i].center_us;
#endif
	}
	if(g_gimbal_mode == mode)   return;

	g_gimbal_mode     = mode;
	g_selftest_active = (mode == GIMBAL_MODE_SWEEP) ? 1 : 0;

	for(i = 0;i < GIMBAL_AXIS_NUM;i++)
	{
		g_axis[i].integral = 0.0f;
		g_axis[i].err_last = 0.0f;
		g_axis[i].vel_us   = 0.0f;
	}

	/* 切模式后视觉伺服必须重新起算, 否则跨模式做差分会算出假速度 */
	s_vis_mode   = 0;
	s_vis_valid  = 0;
	Gimbal_Vis_Reset();

	if(mode == GIMBAL_MODE_SWEEP)
	{
		g_sweep_tick = GIMBAL_NOW_MS();
	}
}

/**************************************************************************
函数功能：设置某轴目标角度, 跟踪模式使用
入口参数：axis 0 是水平轴(PC6), 1 是俯仰轴(PB14)
**************************************************************************/
void Gimbal_Set_Target(u8 axis,float deg)
{
	if(axis >= GIMBAL_AXIS_NUM) return;

	Gimbal_Apply_Target(&g_axis[axis],deg);
	g_axis[axis].manual_us = Gimbal_Deg_To_Us(&g_axis[axis],g_axis[axis].cmd_deg);
}

/**************************************************************************
函数功能：手动模式直接给脉宽, 用于最快确认舵机能不能转
**************************************************************************/
void Gimbal_Set_Manual_Us(u8 axis,int us)
{
	if(axis >= GIMBAL_AXIS_NUM) return;

	g_axis[axis].manual_us = Gimbal_Limiti(us,g_axis[axis].min_us,g_axis[axis].max_us);
	Gimbal_Set_Mode(GIMBAL_MODE_MANUAL);
}

/**************************************************************************
函数功能：手动模式给角度, 内部换算成脉宽
**************************************************************************/
void Gimbal_Set_Manual_Deg(u8 axis,float deg)
{
	if(axis >= GIMBAL_AXIS_NUM) return;

#if GIMBAL_SERVO_CONTINUOUS
	/* A continuous-servo pulse is speed, never angle. Use the bounded
	 * open-loop target path so the command ends at neutral instead of
	 * rotating indefinitely at an angle-derived PWM value. */
	Gimbal_Set_Mode(GIMBAL_MODE_TRACK);
	Gimbal_Set_Target(axis,deg);
#else
	Gimbal_Set_Manual_Us(axis,Gimbal_Deg_To_Us(&g_axis[axis],deg));
#endif
}

/**************************************************************************
函数功能：两轴回中
说明    ：目标角度、轨迹状态、积分一起清零, 避免回中时残留速度
**************************************************************************/
void Gimbal_Center(void)
{
	u8 i;
    s_hold_request = 0;

	g_gimbal_mode     = GIMBAL_MODE_TRACK;
	g_selftest_active = 0;

	for(i = 0;i < GIMBAL_AXIS_NUM;i++)
	{
#if GIMBAL_SERVO_CONTINUOUS
		/* With no angle sensor, neutral can stop the shaft but cannot find a
		 * mechanical home. Preserve the open-loop estimate and stop safely. */
		float estimate = Gimbal_Estimate_Deg(&g_axis[i]);
		g_axis[i].cmd_deg   = estimate;
		g_axis[i].traj_deg  = estimate;
		g_axis[i].manual_us = g_axis[i].center_us;
#else
		g_axis[i].cmd_deg   = g_axis[i].home_deg;
		g_axis[i].manual_us = Gimbal_Deg_To_Us(&g_axis[i],g_axis[i].home_deg);
		g_axis[i].traj_deg  = Gimbal_Us_To_Deg(&g_axis[i],g_axis[i].ccr);
#endif
		g_axis[i].traj_us   = g_axis[i].traj_deg * g_axis[i].us_per_deg;
		g_axis[i].vel_us    = 0.0f;
		g_axis[i].integral  = 0.0f;
		g_axis[i].err_last  = 0.0f;
		g_axis[i].at_limit  = 0;
	}

	/* 回中后视觉伺服交还控制权, 等下一帧有效误差再重新接管 */
	s_vis_mode  = 0;
	s_vis_valid = 0;
	s_vis_mb_pending = 0;
	s_vis_center_pending = 0;
	Gimbal_Vis_Reset();
}

/**************************************************************************
函数功能：中位微调, 机械安装不正时用, 单位 us
**************************************************************************/
void Gimbal_Set_Trim(u8 axis,int offset_us)
{
	if(axis >= GIMBAL_AXIS_NUM) return;

	g_axis[axis].center_us =
		Gimbal_Limiti(g_axis[axis].center_us + offset_us,
		              g_axis[axis].min_us + 100,
		              g_axis[axis].max_us - 100);

	g_axis[axis].manual_us = Gimbal_Deg_To_Us(&g_axis[axis],g_axis[axis].cmd_deg);
}

/**************************************************************************
函数功能：方向取反, dir 为 +1 或 -1
**************************************************************************/
void Gimbal_Set_Dir(u8 axis,s8 dir)
{
	if(axis >= GIMBAL_AXIS_NUM) return;

	g_axis[axis].dir       = (dir < 0) ? -1 : 1;
	g_axis[axis].manual_us = Gimbal_Deg_To_Us(&g_axis[axis],g_axis[axis].cmd_deg);
}

/**************************************************************************
函数功能：设置每度脉宽 (0xC5 cmd=0x14)
入口参数：axis 0/1 单轴, 2 表示两轴一起
          v    每度脉宽, 单位 us/度
说    明：换机械/换舵机后不用重烧固件, 直接下发即可
**************************************************************************/
void Gimbal_Set_Us_Per_Deg(u8 axis,float v)
{
	u8 i;

	v = Gimbal_Limitf(v,GIMBAL_US_PER_DEG_MIN,GIMBAL_US_PER_DEG_MAX);

	if(axis >= GIMBAL_AXIS_NUM)
	{
		for(i = 0;i < GIMBAL_AXIS_NUM;i++) g_axis[i].us_per_deg = v;
	}
	else
	{
		g_axis[axis].us_per_deg = v;
		g_axis[axis].manual_us  = Gimbal_Deg_To_Us(&g_axis[axis],g_axis[axis].cmd_deg);
	}
}

/**************************************************************************
函数功能：PID 使能
**************************************************************************/
void Gimbal_PID_Enable(u8 axis,u8 en)
{
	if(axis >= GIMBAL_AXIS_NUM) return;

	g_axis[axis].pid_en   = en ? 1 : 0;
	g_axis[axis].integral = 0.0f;
	g_axis[axis].err_last = 0.0f;
}

/**************************************************************************
函数功能：PID 参数整定
**************************************************************************/
void Gimbal_PID_Set_Kp(u8 axis,float kp)
{
	if(axis >= GIMBAL_AXIS_NUM) return;
	g_axis[axis].kp = (kp < 0.0f) ? 0.0f : kp;
}

void Gimbal_PID_Set_Ki(u8 axis,float ki)
{
	if(axis >= GIMBAL_AXIS_NUM) return;
	g_axis[axis].ki = (ki < 0.0f) ? 0.0f : ki;
}

void Gimbal_PID_Set_Kd(u8 axis,float kd)
{
	if(axis >= GIMBAL_AXIS_NUM) return;
	g_axis[axis].kd = (kd < 0.0f) ? 0.0f : kd;
}

void Gimbal_PID_Set_Out_Limit(u8 axis,float us)
{
	if(axis >= GIMBAL_AXIS_NUM) return;
	g_axis[axis].out_limit = Gimbal_Limitf(us,0.0f,(float)(SERVO_PWM_MAX - SERVO_PWM_MIN));
}

/**************************************************************************
函数功能：写入反馈角度
说明    ：当前无编码器/IMU, 开环下此值只影响 0x55 反馈字段;
          将来若加编码器, 由驱动任务周期性调用本函数即可接入闭环
**************************************************************************/
void Gimbal_Set_Feedback(u8 axis,float deg)
{
	if(axis >= GIMBAL_AXIS_NUM) return;

	g_axis[axis].feedback = deg;
	g_axis[axis].fb_tick  = GIMBAL_NOW_MS();
}

/**************************************************************************
函数功能：设置轨迹参数 (0xC5 cmd=0x11)
入口参数：max_vel_us 最大速度, 单位 us/s
          max_acc_us 最大加速度, 单位 us/s^2
说    明：内部全程用 us 单位存储, 不再依赖 us/deg 换算,
          所以即使改了每度脉宽, 下发值的物理含义也不变
**************************************************************************/
void Gimbal_Set_Traj(float max_vel_us,float max_acc_us)
{
	u8 i;

	max_vel_us = Gimbal_Limitf(max_vel_us,GIMBAL_TRAJ_VEL_MIN_US,GIMBAL_TRAJ_VEL_MAX_US);
	max_acc_us = Gimbal_Limitf(max_acc_us,GIMBAL_TRAJ_ACC_MIN_US,GIMBAL_TRAJ_ACC_MAX_US);

	for(i = 0;i < GIMBAL_AXIS_NUM;i++)
	{
		g_axis[i].max_vel_us = max_vel_us;
		g_axis[i].max_acc_us = max_acc_us;
	}
}

/**************************************************************************
函数功能：设置角度死区 (0xC5 cmd=0x12), 单位 度
**************************************************************************/
void Gimbal_Set_Deadzone(u8 axis,float deg)
{
	if(axis >= GIMBAL_AXIS_NUM) return;

	g_axis[axis].deadzone = Gimbal_Limitf(deg,0.0f,GIMBAL_DEADZONE_MAX);
}

/**************************************************************************
函数功能：跳过上电自检 (0xC5 cmd=0x13)
**************************************************************************/
void Gimbal_Skip_Selftest(void)
{
	s_boot_selftest   = 0;
	g_selftest_active = 0;
	Gimbal_Center();
}

/**************************************************************************
函数功能：由当前 CCR 反算实际输出角度, 供 0x55 上报
**************************************************************************/
float Gimbal_Get_Actual_Deg(u8 axis)
{
	if(axis >= GIMBAL_AXIS_NUM) return 0.0f;

	return Gimbal_Estimate_Deg(&g_axis[axis]);
}

/**************************************************************************
函数功能：打包 0x55/0x56 用的状态位
**************************************************************************/
u8 Gimbal_Get_Status_Bits(void)
{
	u8 st = 0;

	if(g_link_online)                        st |= GIMBAL_ST_LINK;
	if(g_track_enable)                       st |= GIMBAL_ST_TRACK_EN;
	if(g_axis[GIMBAL_AXIS_UP].at_limit ||
	   g_axis[GIMBAL_AXIS_DOWN].at_limit)    st |= GIMBAL_ST_AT_LIMIT;
	if(g_selftest_active)                    st |= GIMBAL_ST_SELFTEST;
    /* No encoder/IMU readout is fitted. Enabling a PID flag is not feedback. */
    st |= GIMBAL_ST_OPENLOOP;
	if(g_low_voltage)                        st |= GIMBAL_ST_LOWVOLT;
	if(g_handshaked)                         st |= GIMBAL_ST_HANDSHAKED;
    if(Gimbal_Home_Active())                 st |= GIMBAL_ST_HOME_HOLD;

	return st;
}

/**************************************************************************
函数功能：位置式 PID, 输出单位 us, 相对中位的偏移量
说明    ：kp 默认等于 us_per_deg 时与开环角度映射完全等价
          带积分分离: 误差大于 10 度不累积积分
          顶到软限位时冻结积分, 防止积分饱和撞限位异响
**************************************************************************/
static int Gimbal_PID_Calc(GimbalAxis *a,float dt)
{
	float err,out;

	if(dt <= 0.0f) dt = 1.0f / RATE_100_HZ;

	err = a->traj_deg - a->feedback;

	if(a->at_limit)
	{
		a->err_last = err;                  /* 限位: 冻住积分           */
	}
	else if(Gimbal_Limitf(err,-10.0f,10.0f) == err)
	{
		a->integral += err * dt;
		a->integral  = Gimbal_Limitf(a->integral,-a->i_limit,a->i_limit);
		a->err_last  = err;
	}
	else
	{
		a->err_last = err;
	}

	/* 无真实反馈时微分会放大噪声, 这里只用 P + I */
	out = a->kp * err + a->ki * a->integral;

	return (int)Gimbal_Limitf(out,-a->out_limit,a->out_limit);
}

/**************************************************************************
函数功能：梯形速度曲线轨迹规划
说    明：1) 速度/加速度单位都是 us/s, 与 cmd=0x11 下发单位一致
          2) 能在剩余距离内停下时按 sqrt(2*a*dist) 减速, 否则走最大速度
          3) 速度变化受最大加速度限制 => 加速段 / 匀速段 / 减速段
          4) 误差进入死区立即停, 消除人脸微动时的舵机嗡嗡声
**************************************************************************/
static void Gimbal_Traj_Update(GimbalAxis *a,float dt)
{
	float err_deg,dist_us,sgn,v_mag,v_tgt,dv_max,step_deg;

	if(dt <= 0.0f) dt = 1.0f / RATE_100_HZ;
	if(a->us_per_deg <= 0.0f) return;

	err_deg = a->cmd_deg - a->traj_deg;

	if(fabsf(err_deg) <= a->deadzone)
	{
		a->vel_us = 0.0f;
		a->traj_us = a->traj_deg * a->us_per_deg;
		return;
	}

	dist_us = fabsf(err_deg) * a->us_per_deg;
	sgn     = (err_deg > 0.0f) ? 1.0f : -1.0f;

	v_mag = sqrtf(2.0f * a->max_acc_us * dist_us);
	if(v_mag > a->max_vel_us) v_mag = a->max_vel_us;

	v_tgt  = sgn * v_mag;
	dv_max = a->max_acc_us * dt;

	if(v_tgt > a->vel_us + dv_max)      v_tgt = a->vel_us + dv_max;
	else if(v_tgt < a->vel_us - dv_max) v_tgt = a->vel_us - dv_max;

	a->vel_us   = v_tgt;
	step_deg    = a->vel_us * dt / a->us_per_deg;
	a->traj_deg += step_deg;

	/* 不越过目标 */
	if((err_deg > 0.0f && a->traj_deg > a->cmd_deg) ||
	   (err_deg < 0.0f && a->traj_deg < a->cmd_deg))
	{
		a->traj_deg = a->cmd_deg;
		a->vel_us   = 0.0f;
	}

	a->traj_deg = Gimbal_Limitf(a->traj_deg,a->deg_min,a->deg_max);
	a->traj_us  = a->traj_deg * a->us_per_deg;
}

/**************************************************************************
函数功能：清空视觉伺服内部状态
说    明：切模式/回中/收到 0xAA 绝对角度帧时调用, 保证下次接管不抖
**************************************************************************/
void Gimbal_Vis_Reset(void)
{
	u8 i;

	for(i = 0;i < GIMBAL_AXIS_NUM;i++)
	{
		s_vis_err_lp[i]      = 0.0f;
		s_vis_err_lp_last[i] = 0.0f;
		s_vis_px_spd[i]      = 0.0f;
		s_vis_kp_eff[i]      = s_vis_kp_set[i];
        s_vis_ki_eff[i]      = s_vis_ki_set[i];
		s_vis_kd_eff[i]      = s_vis_kd_set[i];
        s_vis_integral[i]=0.0f;
        s_vis_rate[i]=0.0f;
        s_vis_accel[i]=0.0f;
		s_vis_err_deg[i]=0.0f;
		s_vis_err_speed_deg_s[i]=0.0f;
        s_vis_axis_active[i]=0;
        s_vis_reversing[i]=0;
	}

	s_vis_frame_ms = 0;
	s_vis_rx_ms    = GIMBAL_NOW_MS();
	s_vis_conf     = GIMBAL_ERRF_CONF_MAX;   /* 复位回满信, 等同旧行为 */
	s_vis_resume   = 1;
	Gimbal_Microstep_Reset_State();
}

/**************************************************************************
函数功能：设置视觉速度PID的实际参数, 与预留编码器位置PID分开
入口参数：axis=0/1, parameter=0(P)/1(I)/2(D), value为参数原值
说    明：修改参数时清除积分及速度状态, 下一份图像重新起算微分。
**************************************************************************/
void Gimbal_Vis_Set_PID(u8 axis,u8 parameter,float value)
{
    if(axis >= GIMBAL_AXIS_NUM || parameter > 2) return;
    if(parameter == 0) s_vis_kp_set[axis]=Gimbal_Limitf(value,0.0f,5.0f);
    else if(parameter == 1)
    {
#if GIMBAL_MICROSTEP_ENABLE
        /* There is no linear actuator output to integrate.  Retaining I here
         * would accumulate pulses behind the camera and recreate hunting. */
        s_vis_ki_set[axis]=0.0f;
#else
        s_vis_ki_set[axis]=Gimbal_Limitf(value,0.0f,1.0f);
#endif
    }
    else s_vis_kd_set[axis]=Gimbal_Limitf(value,0.0f,1.0f);
    s_vis_kp_eff[axis]=s_vis_kp_set[axis];
    s_vis_ki_eff[axis]=s_vis_ki_set[axis];
    s_vis_kd_eff[axis]=s_vis_kd_set[axis];
    s_vis_integral[axis]=0.0f;
    s_vis_rate[axis]=0.0f;
    s_vis_accel[axis]=0.0f;
    s_vis_axis_active[axis]=0;
    s_vis_resume=1;
}

void Gimbal_Microstep_Set_Config(u8 slot,u16 pulse_us,u16 step_cdeg)
{
    u8 axis,dir_idx;
    if(slot>3 || pulse_us>GIMBAL_MICRO_PULSE_MAX_US ||
       step_cdeg>GIMBAL_MICRO_STEP_MAX_CDEG) return;
    axis=(slot>=2) ? GIMBAL_AXIS_DOWN : GIMBAL_AXIS_UP;
    dir_idx=(slot==0 || slot==2) ? 1 : 0;
    if(pulse_us==0) step_cdeg=0;
    else if(step_cdeg==0) return;
    s_micro_pulse_us[axis][dir_idx]=pulse_us;
    s_micro_step_cdeg[axis][dir_idx]=step_cdeg;
    /* Task-side reset prevents a new calibration value from changing a pulse
     * that was already armed by an older frame. */
    s_micro_abort_request=1;
}

/* 1.24: the reference state machine keeps the old 1.22 authorization
 * clock. It grants a non-accumulating quota of 1..3; real PWM still follows
 * ARMED -> PULSE -> NEUTRAL -> WAIT on the same 50Hz epochs. */
static void Gimbal_Microstep_Update(void)
{
    u8 i,seq=s_vis_seq;
    u32 now=GIMBAL_NOW_MS(),epoch=Servo_PWM_Epoch();
    u32 elapsed=epoch-s_micro_epoch_seen;
    u8 control_ok=(g_gimbal_mode==GIMBAL_MODE_TRACK && s_vis_mode &&
                   s_vis_valid && g_track_enable &&
                   now-s_vis_rx_ms<=GIMBAL_VIS_VALID_TIMEOUT_MS);
    if(s_micro_abort_request || !control_ok)
    {
        Gimbal_Microstep_Reset_State();
        return;
    }
    for(i=0;i<GIMBAL_AXIS_NUM;i++)
    {
        GimbalAxis *a=&g_axis[i];
        MicroRateInput input;
        float predicted,remaining,next_step,age_s;
        u8 di;
        s8 dir;
        int eligible;
        if(s_micro_sample_seq[i]!=seq)
        {
            s_micro_sample_seq[i]=seq;
            s_micro_sample_sent_deg[i]=0.0f;
        }
        age_s=(now-s_vis_rx_ms+GIMBAL_MICRO_PREDICT_MS)*0.001f;
        predicted=s_vis_err_deg[i]+s_vis_err_speed_deg_s[i]*age_s;
        di=predicted>0.0f?1U:0U;
        input.epoch=epoch;
        input.age_ms=now-s_vis_rx_ms;
        input.seq=seq;
        input.control_ok=control_ok;
        input.axis_active=s_vis_axis_active[i];
        input.calibrated=(s_micro_pulse_us[i][di]!=0U && s_micro_step_cdeg[i][di]!=0U);
        input.error_deg=s_vis_err_deg[i];
        input.error_speed_dps=s_vis_err_speed_deg_s[i];
        input.demand_dps=s_vis_rate[i];
        /* The reference clock must run even while the actual axis is busy. */
        eligible=MicroRate_Update(&s_micro_rate[i],&input);
        if(elapsed>1U || !eligible)
        {
            s_micro_rate[i].credits=0;
            s_micro_state[i]=GIMBAL_MICRO_WAIT;
            s_micro_pwm[i]=a->center_us;
            continue;
        }

        if(elapsed)
        {
            if(s_micro_state[i]==GIMBAL_MICRO_PULSE)
            {
                float step;
                di=s_micro_dir[i]>0?1U:0U;
                step=s_micro_step_cdeg[i][di]*0.01f*s_micro_dir[i];
                /* Preloaded pulse has become physical at this epoch. Account
                 * for its known step once before deciding on another one. */
                a->traj_deg=Gimbal_Limitf(a->traj_deg+step,a->deg_min,a->deg_max);
                a->cmd_deg=a->traj_deg;
                a->traj_us=a->traj_deg*a->us_per_deg;
                a->vel_us=0.0f;
                if(s_micro_authorized_seq[i]==seq)s_micro_sample_sent_deg[i]+=step;
                s_micro_pwm[i]=a->center_us;
                s_micro_state[i]=GIMBAL_MICRO_NEUTRAL;
            }
            else if(s_micro_state[i]==GIMBAL_MICRO_NEUTRAL)
            {
                s_micro_pwm[i]=a->center_us;
                s_micro_state[i]=GIMBAL_MICRO_WAIT;
            }
        }

        remaining=predicted-s_micro_sample_sent_deg[i];
        dir=remaining>0.0f?1:-1;
        di=dir>0?1U:0U;
        next_step=s_micro_step_cdeg[i][di]*0.01f;
        /* New direction/quality overrides an old armed plan. A repeated frame
         * may spend another quota only if the delivered steps did not
         * already reach/cross center. Never queue an estimated crossing. */
        if(fabsf(remaining)<=GIMBAL_VIS_STOP_DEG ||
           remaining*s_vis_err_deg[i]<=0.0f ||
           s_micro_pulse_us[i][di]==0U || next_step<=0.0f ||
           (fabsf(s_micro_sample_sent_deg[i])>0.0f && fabsf(remaining)<next_step) ||
           (s_micro_state[i]==GIMBAL_MICRO_ARMED && s_micro_dir[i]!=dir))
        {
            s_micro_rate[i].credits=0;
            s_micro_pwm[i]=a->center_us;
            s_micro_state[i]=GIMBAL_MICRO_WAIT;
            continue;
        }
        if(elapsed && s_micro_state[i]==GIMBAL_MICRO_ARMED)
        {
            if(s_micro_authorized_seq[i]!=seq)
            {
                /* The single already-spent authorization may be rebound to
                 * newer geometry, but it must consume this exposure's slot.
                 * Do not mint another reference authorization or PWM pulse. */
                if(s_micro_rate[i].used_count>=s_micro_rate[i].frame_limit)
                {
                    s_micro_state[i]=GIMBAL_MICRO_WAIT;
                    s_micro_pwm[i]=a->center_us;
                    continue;
                }
                s_micro_rate[i].used_count++;
            }
            int offset=(int)s_micro_pulse_us[i][di]*a->dir*dir;
            s_micro_dir[i]=dir;
            s_micro_authorized_seq[i]=seq;
            s_micro_pwm[i]=Gimbal_Limiti(a->center_us+offset,a->min_us,a->max_us);
            s_micro_state[i]=GIMBAL_MICRO_PULSE;
        }
        if((s_micro_state[i]==GIMBAL_MICRO_IDLE || s_micro_state[i]==GIMBAL_MICRO_WAIT) &&
           MicroRate_Take(&s_micro_rate[i],seq))
        {
            s_micro_dir[i]=dir;
            s_micro_authorized_seq[i]=seq;
            s_micro_state[i]=GIMBAL_MICRO_ARMED;
        }
    }
    s_micro_epoch_seen=epoch;
}

/* Camera error -> bounded angular velocity PID. D uses the derivative of
 * signed error with a positive coefficient, so decreasing error damps motion.
 * Integral anti-windup, acceleration limiting and a short planner lead prevent
 * delayed video from accumulating a distant, stale angle command.
 */
static void Gimbal_Vis_Update(float dt)
{
    u8 i,seq,resume,mode,valid,conf;
    s16 raw_px[GIMBAL_AXIS_NUM];
    u32 rx_ms,now=GIMBAL_NOW_MS();
    float dt_f,raw,raw_deg,filtered,speed,sign,deg_per_px,e,de,integral;
    float rate_raw,rate_target,rate,mag,dynamic_limit,desired_accel,accel_step,target,estimate;
    float confidence;

    /* Even though the applied state is task-owned, other command protocols
     * can reset it from USART3. Take one complete snapshot before computing. */
    taskENTER_CRITICAL();
    mode=s_vis_mode;valid=s_vis_valid;rx_ms=s_vis_rx_ms;
    seq=s_vis_seq;resume=s_vis_resume;conf=s_vis_conf;
    raw_px[GIMBAL_AXIS_UP]=s_vis_err_px[GIMBAL_AXIS_UP];
    raw_px[GIMBAL_AXIS_DOWN]=s_vis_err_px[GIMBAL_AXIS_DOWN];
    if(mode && valid && (seq!=s_vis_seq_seen || resume)) s_vis_resume=0;
    taskEXIT_CRITICAL();

    if(!mode || !valid) return;
    if(now-rx_ms > GIMBAL_VIS_VALID_TIMEOUT_MS)
    {
        s_vis_valid=0;g_track_enable=0;s_vis_resume=1;
        Gimbal_Hold_Current();
        return;
    }
    if(seq==s_vis_seq_seen && !resume) return;
    s_vis_seq_seen=seq;
    dt_f=(resume || s_vis_frame_ms==0) ? dt : (rx_ms-s_vis_frame_ms)*0.001f;
    dt_f=Gimbal_Limitf(dt_f,0.005f,0.200f);
    s_vis_frame_ms=rx_ms;
    confidence=(conf ? conf : 100)*0.01f;

    for(i=0;i<GIMBAL_AXIS_NUM;i++)
    {
        GimbalAxis *a=&g_axis[i];
        raw=(float)raw_px[i];
        deg_per_px=(i==GIMBAL_AXIS_UP) ? GIMBAL_VIS_DEG_PER_PX_X : GIMBAL_VIS_DEG_PER_PX_Y;
        sign=(i==GIMBAL_AXIS_UP) ? GIMBAL_VIS_SIGN_UP : GIMBAL_VIS_SIGN_DOWN;
        raw_deg=raw*deg_per_px*sign;
        if(resume)
        {
            s_vis_err_lp[i]=s_vis_err_lp_last[i]=raw;
            s_vis_px_spd[i]=0.0f;s_vis_integral[i]=0.0f;
            s_vis_rate[i]=0.0f;s_vis_accel[i]=0.0f;
        }
        else if(raw*s_vis_err_lp[i]<0.0f)
        {
            /* Do not drag the old-side filter through center. Reversal dwell
             * is decided later from real PWM magnitudes, not sign noise. */
            s_vis_err_lp[i]=s_vis_err_lp_last[i]=raw;
            s_vis_px_spd[i]=s_vis_integral[i]=0.0f;
        }
        else s_vis_err_lp[i]+=GIMBAL_VIS_ERR_LPF_ALPHA*(raw-s_vis_err_lp[i]);
        filtered=s_vis_err_lp[i];
        s_vis_kp_eff[i]=s_vis_kp_set[i];
        s_vis_ki_eff[i]=s_vis_ki_set[i];
        s_vis_kd_eff[i]=s_vis_kd_set[i];
        estimate=Gimbal_Estimate_Deg(a);
        e=filtered*deg_per_px*sign;
		speed=Gimbal_Limitf((filtered-s_vis_err_lp_last[i])/dt_f,
		                   -GIMBAL_VIS_SPD_MAX,GIMBAL_VIS_SPD_MAX);
		s_vis_err_lp_last[i]=filtered;
		s_vis_px_spd[i]+=GIMBAL_VIS_SPD_LPF_ALPHA*(speed-s_vis_px_spd[i]);
		de=s_vis_px_spd[i]*deg_per_px*sign;
		s_vis_err_deg[i]=e;
		s_vis_err_speed_deg_s[i]=de;

        /* Angular Schmitt deadband: stop close to center, but require a
         * larger error to restart. This removes center hunting without
         * discarding legitimate 0.4-degree corrections. */
        if(!s_vis_axis_active[i])
        {
            if(fabsf(e)<GIMBAL_VIS_START_DEG)
            {
                s_vis_integral[i]=0.0f;s_vis_rate[i]=0.0f;s_vis_accel[i]=0.0f;
                s_vis_px_spd[i]=0.0f;s_vis_err_lp_last[i]=filtered;
                s_vis_reversing[i]=0;
                a->cmd_deg=a->traj_deg=estimate;
                a->traj_us=estimate*a->us_per_deg;a->vel_us=0.0f;
                continue;
            }
            s_vis_axis_active[i]=1;
        }
        else if(fabsf(e)<=GIMBAL_VIS_STOP_DEG && fabsf(raw_deg)<=GIMBAL_VIS_STOP_DEG &&
		        fabsf(de)<=GIMBAL_VIS_STOP_SPEED_DEG_S)
        {
            s_vis_axis_active[i]=0;
            s_vis_integral[i]=0.0f;s_vis_rate[i]=0.0f;s_vis_accel[i]=0.0f;
            s_vis_px_spd[i]=0.0f;s_vis_err_lp_last[i]=filtered;
            s_vis_reversing[i]=0;
            a->cmd_deg=a->traj_deg=estimate;
            a->traj_us=estimate*a->us_per_deg;a->vel_us=0.0f;
            continue;
        }
        integral=Gimbal_Limitf(s_vis_integral[i]+e*dt_f,-GIMBAL_VIS_I_LIMIT,GIMBAL_VIS_I_LIMIT);
        if(s_vis_ki_set[i]<=0.00001f) integral=0.0f;
        rate_raw=(s_vis_kp_set[i]*e+s_vis_ki_set[i]*integral+s_vis_kd_set[i]*de)*confidence;
        if(rate_raw*e<0.0f) rate_raw=0.0f; /* Lead may brake, never drive away from the face. */

        mag=fabsf(e);
        if(mag<=GIMBAL_VIS_NEAR_DEG) dynamic_limit=GIMBAL_VIS_NEAR_MAX_DEG_S;
        else if(mag>=GIMBAL_VIS_FAR_DEG) dynamic_limit=GIMBAL_VIS_MAX_DEG_S;
        else dynamic_limit=GIMBAL_VIS_NEAR_MAX_DEG_S+
             (GIMBAL_VIS_MAX_DEG_S-GIMBAL_VIS_NEAR_MAX_DEG_S)*
             (mag-GIMBAL_VIS_NEAR_DEG)/(GIMBAL_VIS_FAR_DEG-GIMBAL_VIS_NEAR_DEG);
        rate_target=Gimbal_Limitf(rate_raw,-dynamic_limit,dynamic_limit);
        if(fabsf(rate_raw)<=dynamic_limit || rate_raw*e<0.0f) s_vis_integral[i]=integral;

        /* Acceleration plus jerk limiting gives an S-curve. A safety stop
         * still bypasses this path and returns neutral immediately. */
        desired_accel=Gimbal_Limitf((rate_target-s_vis_rate[i])/dt_f,
                                    -GIMBAL_VIS_ACC_DEG_S2,GIMBAL_VIS_ACC_DEG_S2);
        accel_step=GIMBAL_VIS_JERK_DEG_S3*dt_f;
        s_vis_accel[i]=Gimbal_Limitf(desired_accel,
                                    s_vis_accel[i]-accel_step,s_vis_accel[i]+accel_step);
        rate=s_vis_rate[i]+s_vis_accel[i]*dt_f;
        if((rate_target-s_vis_rate[i])*(rate_target-rate)<=0.0f)
        {
            rate=rate_target;
            s_vis_accel[i]=(rate-s_vis_rate[i])/dt_f;
        }
#if GIMBAL_SERVO_CONTINUOUS
        /* A continuous servo consumes velocity, not an accumulated angle goal. */
        target=estimate;
#else
        target=Gimbal_Limitf(a->cmd_deg+rate*dt_f,
                            estimate-GIMBAL_VIS_LEAD_DEG,estimate+GIMBAL_VIS_LEAD_DEG);
#endif
        if((target>=a->deg_max && rate>0.0f) || (target<=a->deg_min && rate<0.0f))
        { s_vis_integral[i]=0.0f;s_vis_accel[i]=0.0f;rate=0.0f; }
        a->cmd_deg=Gimbal_Limitf(target,a->deg_min,a->deg_max);
        s_vis_rate[i]=rate;
    }
}
u8 Gimbal_Vis_Valid(void)
{
	return (s_vis_mode && s_vis_valid &&
            (GIMBAL_NOW_MS() - s_vis_rx_ms <= GIMBAL_VIS_VALID_TIMEOUT_MS)) ? 1 : 0;
}

u8 Gimbal_Vis_Conf(void)
{
	return s_vis_conf;
}

/* Active visual-servo gains, not the unused external-angle PID parameters. */
void Gimbal_Vis_Get_PID(u8 axis,float *kp,float *ki,float *kd)
{
    if(axis >= GIMBAL_AXIS_NUM) return;
    taskENTER_CRITICAL();
    if(kp) *kp = s_vis_kp_eff[axis];
    if(ki) *ki = s_vis_ki_eff[axis];
    if(kd) *kd = s_vis_kd_eff[axis];
    taskEXIT_CRITICAL();
}

s16 Gimbal_Vis_Err_Px(u8 axis)
{
	if(axis >= GIMBAL_AXIS_NUM) return 0;
	return s_vis_err_px[axis];
}

float Gimbal_Vis_Err_Deg(u8 axis)
{
	float scale;
	if(axis >= GIMBAL_AXIS_NUM) return 0.0f;
	scale = (axis==GIMBAL_AXIS_UP) ? GIMBAL_VIS_DEG_PER_PX_X : GIMBAL_VIS_DEG_PER_PX_Y;
	return (float)Gimbal_Vis_Err_Px(axis) * scale;
}

/**************************************************************************
函数功能：按当前模式算出该轴本周期应有的脉宽
说明    ：返回未夹紧的原始值, at_limit 由调用者根据夹紧结果判断
**************************************************************************/
static s16 Gimbal_Observation_S16(float v)
{
    v = Gimbal_Limitf(v,-32768.0f,32767.0f);
    return (s16)((v >= 0.0f) ? v + 0.5f : v - 0.5f);
}

void Gimbal_Get_Observation(GimbalObservation *out)
{
    u8 i;
    u32 age;
    if(out == NULL) return;
    taskENTER_CRITICAL();
    out->flags = Gimbal_Vis_Valid() ? GIMBAL_OBS_VIS_VALID : 0;
    if(Gimbal_Home_Active()) out->flags |= GIMBAL_OBS_HOME_HOLD;
    if(g_gimbal_mode == GIMBAL_MODE_SEARCH) out->flags |= GIMBAL_OBS_SEARCH;
    /* No feedback sensor bits: do not claim the servo is connected/measured. */
    if(g_axis[0].at_limit) out->flags |= GIMBAL_OBS_LIMIT_C6;
    if(g_axis[1].at_limit) out->flags |= GIMBAL_OBS_LIMIT_TILT;
    out->confidence = s_vis_conf ? s_vis_conf : 100;
    age = GIMBAL_NOW_MS() - s_vis_rx_ms;
    out->visual_age_ms = (!s_vis_mode || age > 65534U) ? 65535U : (u16)age;
    out->battery_mv = g_battery_mv;
    out->rx_frames = g_rx_frames;
    out->rx_errors = g_rx_errors;
    out->mode = g_gimbal_mode;
    out->status = Gimbal_Get_Status_Bits();
    for(i = 0;i < GIMBAL_AXIS_NUM;i++)
    {
        GimbalAxis *a = &g_axis[i];
        GimbalAxisObservation *b = &out->axis[i];
        b->cmd_cdeg = Gimbal_Observation_S16((g_gimbal_mode==GIMBAL_MODE_MANUAL ?
                          Gimbal_Us_To_Deg(a,a->manual_us) : a->cmd_deg) * 100.0f);
        b->plan_cdeg = Gimbal_Observation_S16(a->traj_deg * 100.0f);
        b->estimate_cdeg = Gimbal_Observation_S16(Gimbal_Estimate_Deg(a) * 100.0f);
        b->pwm_us = Servo_Output_Enabled() ? (u16)a->ccr : 0;
        b->plan_dps10 = Gimbal_Observation_S16(a->vel_us / a->us_per_deg * 10.0f);
        b->error_px = s_vis_err_px[i];
        b->kp100 = (u16)(s_vis_kp_eff[i] * 100.0f + 0.5f);
        b->ki100 = (u16)(s_vis_ki_eff[i] * 100.0f + 0.5f);
        b->kd100 = (u16)(s_vis_kd_eff[i] * 100.0f + 0.5f);
        b->min_cdeg = Gimbal_Observation_S16(a->deg_min * 100.0f);
        b->max_cdeg = Gimbal_Observation_S16(a->deg_max * 100.0f);
    }
    taskEXIT_CRITICAL();
}

void Gimbal_Search_Enable(u8 enabled)
{
#if GIMBAL_MICROSTEP_ENABLE
    /* Search has no camera correction and would have to guess continuous
     * velocity through the measured dead zone.  Keep it disabled until all
     * four direction steps have been physically calibrated. */
    if(enabled)
    {
        s_search_enabled=0;
        if(g_gimbal_mode==GIMBAL_MODE_SEARCH) Gimbal_Set_Mode(GIMBAL_MODE_TRACK);
        return;
    }
#endif
    if(enabled)
    {
        if(s_search_enabled) return;
        s_search_enabled=1;
        s_search_last_target=GIMBAL_NOW_MS()-GIMBAL_SEARCH_RESUME_MS;
    }
    else
    {
        s_search_enabled=0;
        if(g_gimbal_mode==GIMBAL_MODE_SEARCH) Gimbal_Set_Mode(GIMBAL_MODE_TRACK);
        Gimbal_Hold_Current();
        s_vis_mode=s_vis_valid=0;g_track_enable=0;
        Gimbal_Vis_Reset();
    }
}

static u8 Gimbal_Search_Arrived(u8 axis)
{
    GimbalAxis *a=&g_axis[axis];
    return (fabsf(a->cmd_deg-Gimbal_Get_Actual_Deg(axis))<0.4f &&
            fabsf(a->vel_us)<a->us_per_deg) ? 1 : 0;
}

static void Gimbal_Search_Update(void)
{
    static const float row[4]={0.0f,-GIMBAL_SEARCH_TILT_SPAN_DEG,0.0f,GIMBAL_SEARCH_TILT_SPAN_DEG};
    if(!s_search_enabled || Gimbal_Home_Active() || !g_link_online || Gimbal_Vis_Valid()) return;
    if(g_gimbal_mode==GIMBAL_MODE_TRACK)
    {
        if(GIMBAL_NOW_MS()-s_search_last_target<GIMBAL_SEARCH_RESUME_MS) return;
        Gimbal_Hold_Current();
        Gimbal_Set_Mode(GIMBAL_MODE_SEARCH);
        s_search_direction=-1;s_search_row=0;s_search_tilt_phase=1;
        Gimbal_Set_Target(1,g_axis[1].home_deg);
    }
    if(g_gimbal_mode!=GIMBAL_MODE_SEARCH) return;
    if(s_search_tilt_phase)
    {
        if(!Gimbal_Search_Arrived(1)) return;
        s_search_tilt_phase=0;
        Gimbal_Set_Target(0,g_axis[0].home_deg+s_search_direction*GIMBAL_SEARCH_PAN_SPAN_DEG);
    }
    else if(Gimbal_Search_Arrived(0))
    {
        s_search_direction=(s8)-s_search_direction;
        s_search_row=(u8)((s_search_row+1)%4);
        s_search_tilt_phase=1;
        Gimbal_Set_Target(1,g_axis[1].home_deg+row[s_search_row]);
    }
}

#if GIMBAL_SERVO_CONTINUOUS
/**************************************************************************
函数功能：连续旋转舵机的速度控制
说明    ：err = 目标角 - 估算角; 速度 = KP*err(限幅), 积分估算角;
          进入死区立即输出 1500us 停转。角度靠软件估算(无真实反馈)。
**************************************************************************/
static int Gimbal_Continuous_Step(GimbalAxis *a,u8 idx,float dt)
{
	float err,w,us,offset,span,max_speed,max_acc,prev_w,min_offset;
    int desired;
	if(dt <= 0.0f) dt = 1.0f / RATE_100_HZ;
#if GIMBAL_MICROSTEP_ENABLE
    if(g_gimbal_mode==GIMBAL_MODE_TRACK)
    {
        /* Visual tracking is exclusively frame-gated microstep.  Absolute
         * 0xAA targets stay neutral on a continuous servo because there is no
         * encoder with which to make them safe. */
        a->vel_us=0.0f;
        return s_vis_mode ? s_micro_pwm[idx] : a->center_us;
    }
    if(g_gimbal_mode==GIMBAL_MODE_SEARCH)
    {
        a->vel_us=0.0f;
        return a->center_us;
    }
#endif
    if(g_gimbal_mode==GIMBAL_MODE_TRACK && s_vis_mode)
    {
        w=(s_vis_valid && GIMBAL_NOW_MS()-s_vis_rx_ms<=GIMBAL_VIS_VALID_TIMEOUT_MS)
            ? s_vis_rate[idx] : 0.0f;
        if(s_vis_reversing[idx])
        {
            if(GIMBAL_NOW_MS()-s_vis_reverse_tick[idx]<GIMBAL_VIS_REVERSE_MS) w=0.0f;
            else s_vis_reversing[idx]=0;
        }
        if((a->traj_deg>=a->deg_max && w>0.0f) || (a->traj_deg<=a->deg_min && w<0.0f)) w=0.0f;
        a->cmd_deg=a->traj_deg;
        if(fabsf(w)<0.00001f)
        {
            a->vel_us=0.0f;
            return a->center_us; /* Stop immediately; no tail from a PWM ramp. */
        }
    }
    else
    {
		err = a->cmd_deg - a->traj_deg;
		if(fabsf(err) <= a->deadzone)
		{
			a->vel_us = 0.0f;
			return a->center_us;               /* 1500us = 停转 */
		}
		max_speed=GIMBAL_CONT_MAX_DEG_S;
		max_acc=GIMBAL_CONT_ACC_DEG_S2;
		if(g_gimbal_mode==GIMBAL_MODE_SEARCH)
		{
			max_speed=(idx==GIMBAL_AXIS_UP) ? GIMBAL_SEARCH_PAN_DEG_S : GIMBAL_SEARCH_TILT_DEG_S;
			max_acc=GIMBAL_SEARCH_ACC_DEG_S2;
		}
		w=Gimbal_Limitf(GIMBAL_CONT_KP*err,-max_speed,max_speed);
		if(fabsf(w)*dt>fabsf(err)) w=err/dt; /* Do not cross the estimated target. */
		prev_w=(a->us_per_deg>0.0001f) ? a->vel_us/a->us_per_deg : 0.0f;
		w=Gimbal_Limitf(w,prev_w-max_acc*dt,prev_w+max_acc*dt);
		if(fabsf(w)*dt>fabsf(err)) w=err/dt;
		w=Gimbal_Limitf(w,-max_speed,max_speed);
    }
    span=(idx==GIMBAL_AXIS_DOWN) ? GIMBAL_CONT_TILT_SPAN_US : GIMBAL_CONT_SPAN_US;
    offset=(w/GIMBAL_CONT_MAX_DEG_S)*span;
	if(idx==GIMBAL_AXIS_DOWN)
		min_offset=(w<0.0f) ? GIMBAL_CONT_TILT_MIN_NEG_US : GIMBAL_CONT_TILT_MIN_POS_US;
	else
		min_offset=(w<0.0f) ? GIMBAL_CONT_PAN_MIN_NEG_US : GIMBAL_CONT_PAN_MIN_POS_US;
	if(g_gimbal_mode==GIMBAL_MODE_TRACK && s_vis_mode && fabsf(offset)<min_offset)
		offset=(w<0.0f) ? -min_offset : min_offset;
    us=(float)a->center_us+a->dir*offset;
    desired=(int)(us+0.5f);
    if(g_gimbal_mode==GIMBAL_MODE_TRACK && s_vis_mode)
    {
		/* Only a loaded reversal needs neutral dwell. Near-center sign noise is
		 * absorbed by the angular Schmitt deadband and PWM ramp. */
        if((desired-a->center_us)*(a->ccr-a->center_us)<0 &&
		   fabsf((float)(desired-a->center_us))>=GIMBAL_VIS_REVERSE_MIN_US &&
		   fabsf((float)(a->ccr-a->center_us))>=GIMBAL_VIS_REVERSE_MIN_US)
        {
            s_vis_reversing[idx]=1;s_vis_reverse_tick[idx]=GIMBAL_NOW_MS();
            a->vel_us=0.0f;return a->center_us;
        }
        desired=Gimbal_Limiti(desired,a->ccr-GIMBAL_VIS_PWM_STEP_US,a->ccr+GIMBAL_VIS_PWM_STEP_US);
        /* This remains an open-loop estimate. Follow delivered pulses, not
         * an accumulated undelivered velocity or an alleged measured angle. */
        w=(desired-a->center_us)*a->dir*GIMBAL_CONT_MAX_DEG_S/span;
    }
	a->traj_deg = Gimbal_Limitf(a->traj_deg + w * dt,a->deg_min,a->deg_max);
	a->traj_us  = a->traj_deg * a->us_per_deg;
	a->vel_us   = w * a->us_per_deg;
	return desired;
}
#endif

static int Gimbal_Target_Us(GimbalAxis *a,u8 idx,float dt)
{
	int us;

#if GIMBAL_SERVO_CONTINUOUS
	/* 连续旋转舵机: 跟踪/搜索都用速度控制, 到角即停(1500us) */
	if(g_gimbal_mode == GIMBAL_MODE_TRACK || g_gimbal_mode == GIMBAL_MODE_SEARCH)
		return Gimbal_Continuous_Step(a,idx,dt);
#endif

	switch(g_gimbal_mode)
	{
		case GIMBAL_MODE_STOP:
#if GIMBAL_SERVO_CONTINUOUS
			return a->center_us;   /* 连续旋转: 停转必须回1500us, 不能冻结速度脉宽 */
#else
			return a->ccr;      /* 冻结, 保持当前输出 */
#endif

		case GIMBAL_MODE_MANUAL:
			return Gimbal_Limiti(a->manual_us,a->min_us,a->max_us);

		case GIMBAL_MODE_SWEEP:
		{
			u32   el = GIMBAL_NOW_MS() - g_sweep_tick;
			float ph;

			/* 上电后先在中位静置一段时间:
			   1) 等电源轨稳定, 避免两个舵机同时启动的浪涌把板子拉低
			      (供电不足时 ST-LINK 会报 USB communication error);
			   2) 静置窗口内可以正常连上 ST-Link 下载, 不会被舵机动作打断 */
			if(el < GIMBAL_SELFTEST_DELAY_MS) return a->center_us;

			ph = (float)(el - GIMBAL_SELFTEST_DELAY_MS) / (float)g_sweep_period;
			if(idx == GIMBAL_AXIS_DOWN) ph += 0.5f;   /* 两轴反相, 便于区分通道 */
			ph -= (float)(int)ph;

			us = a->center_us + (int)((float)g_sweep_amp * sinf(6.28318531f * ph));
			return us;
		}

		case GIMBAL_MODE_SEARCH:
        {
            float velocity=a->max_vel_us,acceleration=a->max_acc_us;
            float speed=(idx==0) ? GIMBAL_SEARCH_PAN_DEG_S : GIMBAL_SEARCH_TILT_DEG_S;
            a->max_vel_us=speed*a->us_per_deg;
            a->max_acc_us=GIMBAL_SEARCH_ACC_DEG_S2*a->us_per_deg;
            Gimbal_Traj_Update(a,dt);
            a->max_vel_us=velocity;a->max_acc_us=acceleration;
            return Gimbal_Deg_To_Us_Raw(a,a->traj_deg);
        }
		case GIMBAL_MODE_TRACK:
		default:
			Gimbal_Traj_Update(a,dt);

			if(a->pid_en && (GIMBAL_NOW_MS() - a->fb_tick <= GIMBAL_FB_TIMEOUT_MS))
			{
				us = a->center_us + a->dir * Gimbal_PID_Calc(a,dt);
			}
			else
			{
				a->integral = 0.0f;
				a->err_last = 0.0f;
				us = Gimbal_Deg_To_Us_Raw(a,a->traj_deg);
			}
			return us;
	}
}

/**************************************************************************
函数功能：中止上电自检(收到首个合法下行帧时调用)
**************************************************************************/
static void Gimbal_Abort_Boot_Selftest(void)
{
	if(!s_boot_selftest) return;

	s_boot_selftest   = 0;
	g_selftest_active = 0;

	if(g_gimbal_mode == GIMBAL_MODE_SWEEP)
	{
		Gimbal_Center();
	}
}

/**************************************************************************
函数功能：跟踪帧处理, 上位机下发
**************************************************************************/
static void Gimbal_Handle_Track_Frame(const u8 *buf)
{
	u8 i,sum = 0,flag;
	short up,dn;

	if(buf[GIMBAL_FRAME_LEN-1] != GIMBAL_FRAME_TAIL)
	{
		CamComm_Count_Error(CAM_ERR_LEN);
		return;
	}

	for(i = 1;i < GIMBAL_FRAME_LEN-2;i++) sum ^= buf[i];
	if(sum != buf[GIMBAL_FRAME_LEN-2])
	{
		CamComm_Count_Error(CAM_ERR_XOR);
		return;
	}

	up   = (short)(((u16)buf[1] << 8) | buf[2]);
	dn   = (short)(((u16)buf[3] << 8) | buf[4]);
	flag = buf[5];

	CamComm_Count_Frame();
	Gimbal_Abort_Boot_Selftest();

	s_last_frame_ms = GIMBAL_NOW_MS();
	g_link_online = 1;
    if(!(flag & (GIMBAL_FLAG_ENABLE|GIMBAL_FLAG_CENTER)))
    {
        Gimbal_Set_Mode(GIMBAL_MODE_STOP);
        return;
    }
    if(Gimbal_Home_Active()) return;

	s_search_enabled=0; /* Absolute/manual commands revoke automatic search. */
	Gimbal_Set_Mode(GIMBAL_MODE_TRACK);

	/* 旧协议是"绝对角度", 与 0xAB 视觉伺服互斥: 收到 0xAA 就交回绝对角度 */
	s_vis_mode  = 0;
	s_vis_valid = 0;
	Gimbal_Vis_Reset();

	if(flag & GIMBAL_FLAG_CENTER)
	{
		Gimbal_Center();
		g_track_enable = 0;
	}
	else if(flag & GIMBAL_FLAG_ENABLE)
	{
		/* int16 解析后先夹紧再进规划器, 越界值不许直接写入 */
		s_hold_request = 0;
		Gimbal_Set_Target(GIMBAL_AXIS_UP  ,up * 0.01f);
		Gimbal_Set_Target(GIMBAL_AXIS_DOWN,dn * 0.01f);
		g_track_enable = 1;
	}
	else
	{
        s_hold_request = 1;
		g_track_enable = 0;
	}

	s_last_frame_ms = GIMBAL_NOW_MS();
	g_link_online   = 1;
}

/**************************************************************************
函数功能：视觉误差帧(0xAB)处理 —— 只做校验 + 存像素误差, 不在这里跑浮点
说    明：1) 角度换算/增益调度/增量累加全部在 100Hz 的 Gimbal_Task 里做,
            中断里绝不调用 expf, 也不做任何发送
          2) flag.bit0=0(目标丢失) 时只把 s_vis_valid 清 0, 不动目标角,
            任务侧据此"保持不动", 恢复时重新起算滤波器, 不会突跳
**************************************************************************/
static void Gimbal_Handle_Err_Frame(const u8 *buf)
{
	u8 i,sum = 0,flag;
	short ex,ey;

	if(buf[GIMBAL_ERRF_FRAME_LEN-1] != GIMBAL_ERRF_FRAME_TAIL)
	{
		CamComm_Count_Error(CAM_ERR_LEN);
		return;
	}

	/* XOR = byte1 ^ byte2 ^ ... ^ byte7, 即帧头之后到 XOR 之前 */
	for(i = 1;i < GIMBAL_ERRF_FRAME_LEN-2;i++) sum ^= buf[i];
	if(sum != buf[GIMBAL_ERRF_FRAME_LEN-2])
	{
		CamComm_Count_Error(CAM_ERR_XOR);
		return;
	}

	CamComm_Count_Frame();
	Gimbal_Abort_Boot_Selftest();

	ex   = (short)(((u16)buf[1] << 8) | buf[2]);
	ey   = (short)(((u16)buf[3] << 8) | buf[4]);
	flag = buf[5];

	/* 本帧合法 => 链路在线, 与 0xAA/0xC5 同样刷新 */
	s_last_frame_ms = GIMBAL_NOW_MS();
	g_link_online   = 1;
    if(Gimbal_Home_Active()) return;

	/* ISR only publishes a complete latest-value snapshot. CENTER is latched
	 * separately so a following visual frame cannot erase a safety command
	 * before the 100Hz task gets CPU time. */
	if(flag & GIMBAL_ERRF_FLAG_CENTER)
	{
		s_vis_center_pending = 1;
		s_vis_mb_pending = 0;
		return;
	}
	s_vis_mb_err_px[GIMBAL_AXIS_UP] = ex;
	s_vis_mb_err_px[GIMBAL_AXIS_DOWN] = ey;
	s_vis_mb_conf = (buf[6] > GIMBAL_ERRF_CONF_MAX) ? GIMBAL_ERRF_CONF_MAX : buf[6];
	s_vis_mb_flag = flag;
	s_vis_mb_rx_ms = s_last_frame_ms;
	s_vis_mb_pending = 1; /* Publish last, after every field is complete. */
}

/* Consume at most one visual command per control tick. Repeated camera
 * frames overwrite the mailbox, so stale errors can never form a queue. */
static void Gimbal_Apply_Vis_Mailbox(void)
{
	u8 pending,center,flag,conf;
	s16 ex,ey;
	u32 rx_ms;

	taskENTER_CRITICAL();
	center = s_vis_center_pending;
	if(center)
	{
		s_vis_center_pending = 0;
		s_vis_mb_pending = 0;
		pending = 0;
	}
	else
	{
		pending = s_vis_mb_pending;
		ex = s_vis_mb_err_px[GIMBAL_AXIS_UP];
		ey = s_vis_mb_err_px[GIMBAL_AXIS_DOWN];
		conf = s_vis_mb_conf;
		flag = s_vis_mb_flag;
		rx_ms = s_vis_mb_rx_ms;
		s_vis_mb_pending = 0;
	}
	taskEXIT_CRITICAL();

	if(center)
	{
		Gimbal_Center();
		s_vis_mode = 0;
		s_vis_valid = 0;
		g_track_enable = 0;
		return;
	}
	if(!pending) return;

	s_vis_conf = conf;
	s_vis_rx_ms = rx_ms;

	/* 目标有效: 刷新误差, (必要时)接管控制权 */
	if(flag & GIMBAL_ERRF_FLAG_VALID)
	{
		/* 视觉伺服只在跟踪模式下工作; 手动/扫幅/冻结期间不抢控制权,
		   但一旦用户主动打开视觉追踪, 这里就把模式拉回 TRACK */
		if(g_gimbal_mode == GIMBAL_MODE_SWEEP || g_gimbal_mode == GIMBAL_MODE_SEARCH ||
		   g_gimbal_mode == GIMBAL_MODE_STOP)
		{
			Gimbal_Set_Mode(GIMBAL_MODE_TRACK);
		}
		if(g_gimbal_mode == GIMBAL_MODE_MANUAL)
		{
			/* 手动模式不抢, 避免和调试指令打架 */
			return;
		}

        s_hold_request = 0;
		s_search_last_target=GIMBAL_NOW_MS();
		s_vis_err_px[GIMBAL_AXIS_UP  ] = ex;
		s_vis_err_px[GIMBAL_AXIS_DOWN] = ey;

		if(!s_vis_valid)
		{
			/* 从"丢目标/刚接管"恢复: 让任务侧重起算滤波器, 不跨空档做差分 */
			s_vis_resume = 1;
		}

		if(!s_vis_mode)
		{
			/* 刚接管: 从"当前实际角度"起步做增量, 避免第一次就跳变 */
			g_axis[GIMBAL_AXIS_UP  ].cmd_deg =
				Gimbal_Estimate_Deg(&g_axis[GIMBAL_AXIS_UP  ]);
			g_axis[GIMBAL_AXIS_DOWN].cmd_deg =
				Gimbal_Estimate_Deg(&g_axis[GIMBAL_AXIS_DOWN]);
		}

		s_vis_mode     = 1;
		s_vis_valid    = 1;
		s_vis_seq++;
		g_track_enable = 1;
	}
	else
	{
		/* Target loss is applied in the control task, so neutral output is
		 * deterministic and no partially updated ISR state can leak through. */
		if(!(s_search_enabled && g_gimbal_mode==GIMBAL_MODE_SEARCH))
			Gimbal_Hold_Current();
		s_vis_valid    = 0;
		g_track_enable = 0;
	}
}

/**************************************************************************
函数功能：调试/标定帧处理
**************************************************************************/
static void Gimbal_Handle_Cmd_Frame(const u8 *buf)
{
	u8 i,sum = 0,cmd,axis;
	short a1,a2,a3;

	if(buf[GIMBAL_CMD_FRAME_LEN-1] != GIMBAL_CMD_FRAME_TAIL)
	{
		CamComm_Count_Error(CAM_ERR_LEN);
		return;
	}

	for(i = 1;i < GIMBAL_CMD_FRAME_LEN-2;i++) sum ^= buf[i];
	if(sum != buf[GIMBAL_CMD_FRAME_LEN-2])
	{
		CamComm_Count_Error(CAM_ERR_XOR);
		return;
	}

	cmd = buf[1];
	a1  = (short)(((u16)buf[2] << 8) | buf[3]);
	a2  = (short)(((u16)buf[4] << 8) | buf[5]);
	a3  = (short)(((u16)buf[6] << 8) | buf[7]);

	CamComm_Count_Frame();

	/* 握手请求优先处理, 并立即中止上电自检(不阻塞首帧响应) */
	if(cmd == GIMBAL_CMD_HANDSHAKE)
	{
		g_handshaked = 1;
		Gimbal_Abort_Boot_Selftest();
		CamComm_Request_Handshake();      /* 只置标志, 任务里组帧发 0x58 */
		s_last_frame_ms = GIMBAL_NOW_MS();
		g_link_online   = 1;
		return;
	}

	Gimbal_Abort_Boot_Selftest();

	s_last_frame_ms = GIMBAL_NOW_MS();
	g_link_online   = 1;

    if(cmd==0x0D) { Gimbal_Set_Mode(GIMBAL_MODE_STOP);return; }
    if(Gimbal_Home_Active()) return;
	switch(cmd)
	{
        case GIMBAL_CMD_MICROSTEP_CONFIG:
            Gimbal_Microstep_Set_Config((u8)a1,(u16)a2,(u16)a3);
            break;
        case GIMBAL_CMD_CALIBRATION_PULSE:
            /* A stopped MCU owns the timeout even if the host/UI disconnects.
             * This is a short electrical probe, not an angle or sweep request. */
            if(g_gimbal_mode!=GIMBAL_MODE_STOP || a1<0 || a1>=GIMBAL_AXIS_NUM ||
               a2< -20 || a2>20 || a3<20 || a3>150) break;
            Gimbal_Set_Mode(GIMBAL_MODE_MANUAL);
            for(axis=0;axis<GIMBAL_AXIS_NUM;axis++)
                g_axis[axis].manual_us=g_axis[axis].center_us;
            g_axis[a1].manual_us+=a2;
            s_pulse_active=1;s_pulse_tick=GIMBAL_NOW_MS();s_pulse_duration=(u16)a3;
            break;
        case GIMBAL_CMD_VIS_PID:
            Gimbal_Vis_Set_PID((u8)a1,(u8)a2,a3*0.001f);
            break;
        case GIMBAL_CMD_SEARCH:
            Gimbal_Search_Enable(a1==1);
            break;
		case 0x01:   /* 手动脉宽 */
            s_search_enabled=0;
			Gimbal_Set_Manual_Us(GIMBAL_AXIS_UP  ,a1);
			Gimbal_Set_Manual_Us(GIMBAL_AXIS_DOWN,a2);
			break;

		case 0x02:   /* 手动角度, 单位 0.01 度 */
            s_search_enabled=0;
			Gimbal_Set_Mode(GIMBAL_MODE_MANUAL);
			Gimbal_Set_Target(GIMBAL_AXIS_UP  ,a1 * 0.01f);
			Gimbal_Set_Target(GIMBAL_AXIS_DOWN,a2 * 0.01f);
			break;

		case 0x03:   /* 回中 */
            s_search_enabled=0;
			Gimbal_Center();
			break;

		case 0x04:   /* 扫幅测试, a1 是周期ms, a2 是幅度us */
			g_sweep_period = (a1 < 500) ? 500 : (u16)a1;
			g_sweep_amp    = Gimbal_Limiti(a2,0,900);
			Gimbal_Set_Mode(GIMBAL_MODE_SWEEP);
			g_sweep_tick   = GIMBAL_NOW_MS();
			break;

		case 0x05:   /* 中位微调, a1 是轴, a2 是偏移us */
			Gimbal_Set_Trim((u8)a1,a2);
			break;

		case 0x06:   /* PID 使能, a1 是轴, a2 是 1 或 0 */
			Gimbal_PID_Enable((u8)a1,(u8)a2);
			break;

		case 0x07:   /* Kp, a2 是 Kp 乘以 100 */
			Gimbal_PID_Set_Kp((u8)a1,a2 * 0.01f);
			break;

		case 0x08:   /* Ki, a2 是 Ki 乘以 100 */
			Gimbal_PID_Set_Ki((u8)a1,a2 * 0.01f);
			break;

		case 0x09:   /* Kd, a2 是 Kd 乘以 100 */
			Gimbal_PID_Set_Kd((u8)a1,a2 * 0.01f);
			break;

		case 0x0A:   /* 输出限幅, a2 是限幅us */
			Gimbal_PID_Set_Out_Limit((u8)a1,(float)a2);
			break;

		case 0x0B:   /* 方向, a2 是 +1 或 -1 */
			Gimbal_Set_Dir((u8)a1,(a2 < 0) ? -1 : 1);
			break;

		case 0x0C:   /* 外部反馈, 单位 0.01 度 */
			Gimbal_Set_Feedback(GIMBAL_AXIS_UP  ,a1 * 0.01f);
			Gimbal_Set_Feedback(GIMBAL_AXIS_DOWN,a2 * 0.01f);
			break;

		case 0x0D:   /* 冻结输出 */
            s_search_enabled=0;
			Gimbal_Set_Mode(GIMBAL_MODE_STOP);
			break;

		case 0x0E:   /* 恢复跟踪 */
			Gimbal_Set_Mode(GIMBAL_MODE_TRACK);
			break;

		case 0x0F:   /* 恢复默认: 回中 + 关PID + 标定复位 */
			for(axis = 0;axis < GIMBAL_AXIS_NUM;axis++)
			{
				Gimbal_Set_Dir(axis,1);
				Gimbal_PID_Enable(axis,0);
				Gimbal_PID_Set_Kp(axis,GIMBAL_US_PER_DEG);
				Gimbal_PID_Set_Ki(axis,0.0f);
				Gimbal_PID_Set_Kd(axis,0.0f);
				Gimbal_PID_Set_Out_Limit(axis,400.0f);
				Gimbal_Set_Deadzone(axis,GIMBAL_DEADZONE_DEF);
			}
			Gimbal_Set_Us_Per_Deg(2,GIMBAL_US_PER_DEG);
			Gimbal_Set_Traj(GIMBAL_TRAJ_VEL_DEF_US,GIMBAL_TRAJ_ACC_DEF_US);
			Gimbal_Center();
			break;

		/*---- 本次新增 ----*/
		case GIMBAL_CMD_TRAJ_PARAM:    /* 0x11 轨迹参数 */
			Gimbal_Set_Traj((float)a1,(float)a2);
			break;

		case GIMBAL_CMD_DEADZONE:      /* 0x12 角度死区 */
			Gimbal_Set_Deadzone((u8)a1,a2 * 0.1f);
			break;

		case GIMBAL_CMD_SKIP_SELFTEST: /* 0x13 跳过自检 */
			Gimbal_Skip_Selftest();
			break;

		case GIMBAL_CMD_SET_US_PER_DEG:/* 0x14 每度脉宽, a2 是 us/度 乘以 100 */
			Gimbal_Set_Us_Per_Deg((u8)a1,a2 * 0.01f);
			break;

		default:
			break;
	}
}

/**************************************************************************
函数功能：整帧错误分类(仅在整帧校验失败时调用), 用于 0x59 错误细分
返回  值：CAM_ERR_LEN / CAM_ERR_XOR
说    明：先看帧尾再看 XOR —— 帧尾不对说明是丢字节/错位, 帧尾对而 XOR
          不对才是真的位翻转/干扰。这样 0x59 的上报才有诊断价值。
**************************************************************************/
static u8 Gimbal_Frame_Err_Kind(const u8 *buf)
{
	u8 i,sum = 0,len,tail;

	if(buf[0] == GIMBAL_FRAME_HEAD)          { len = GIMBAL_FRAME_LEN;     tail = GIMBAL_FRAME_TAIL;     }
	else if(buf[0] == GIMBAL_CMD_FRAME_HEAD) { len = GIMBAL_CMD_FRAME_LEN; tail = GIMBAL_CMD_FRAME_TAIL; }
	else if(buf[0] == GIMBAL_ERRF_FRAME_HEAD){ len = GIMBAL_ERRF_FRAME_LEN;tail = GIMBAL_ERRF_FRAME_TAIL;}
	else return CAM_ERR_HEAD;

	if(buf[len-1] != tail) return CAM_ERR_LEN;

	for(i = 1;i < len-2;i++) sum ^= buf[i];
	if(sum != buf[len-2]) return CAM_ERR_XOR;

	return CAM_ERR_LEN;
}

/**************************************************************************
函数功能：整帧校验(帧尾 + XOR), 只判合法性, 不产生副作用
**************************************************************************/
static u8 Gimbal_Frame_Valid(const u8 *buf)
{
	u8 i,sum = 0,len,tail,chk;

	if(buf[0] == GIMBAL_FRAME_HEAD)
	{
		len  = GIMBAL_FRAME_LEN;
		tail = GIMBAL_FRAME_TAIL;
	}
	else if(buf[0] == GIMBAL_CMD_FRAME_HEAD)
	{
		len  = GIMBAL_CMD_FRAME_LEN;
		tail = GIMBAL_CMD_FRAME_TAIL;
	}
	else if(buf[0] == GIMBAL_ERRF_FRAME_HEAD)
	{
		len  = GIMBAL_ERRF_FRAME_LEN;
		tail = GIMBAL_ERRF_FRAME_TAIL;
	}
	else
	{
		return 0;
	}

	chk = buf[len-1];
	if(chk != tail) return 0;

	for(i = 1;i < len-2;i++) sum ^= buf[i];
	if(sum != buf[len-2]) return 0;

	return 1;
}

/**************************************************************************
函数功能：把通过校验的整帧分发到对应的处理函数
**************************************************************************/
static void Gimbal_Dispatch_Frame(const u8 *buf)
{
	if(buf[0] == GIMBAL_FRAME_HEAD)      Gimbal_Handle_Track_Frame(buf);
	else if(buf[0] == GIMBAL_CMD_FRAME_HEAD) Gimbal_Handle_Cmd_Frame(buf);
	else if(buf[0] == GIMBAL_ERRF_FRAME_HEAD)Gimbal_Handle_Err_Frame(buf);
}

/**************************************************************************
函数功能：帧头 -> 该帧总长度, 非帧头返回 0
说明    ：0xAA 8字节绝对角度帧, 0xC5 10字节调试帧, 0xAB 10字节误差帧
**************************************************************************/
static u8 Gimbal_Head_Len(u8 c)
{
	if(c == GIMBAL_FRAME_HEAD)     return GIMBAL_FRAME_LEN;
	if(c == GIMBAL_CMD_FRAME_HEAD) return GIMBAL_CMD_FRAME_LEN;
	if(c == GIMBAL_ERRF_FRAME_HEAD)return GIMBAL_ERRF_FRAME_LEN;
	return 0;
}

/**************************************************************************
UART3 byte parser: validate fixed lengths, then slide one byte on failure.
Payload bytes AA/AB/C5 are legal and never restart a complete valid frame.
A 20ms gap expires any partial packet, including before a new byte arrives.
**************************************************************************/
void Gimbal_Parse_Byte(u8 data)
{
    u8 len;
    u32 now = GIMBAL_NOW_MS();

    if(rx_cnt && (now - rx_last_ms > GIMBAL_RX_INFRAME_MS))
    {
        rx_cnt = 0;
        CamComm_Count_Error(CAM_ERR_LEN);
    }
    rx_last_ms = now;

    if((rx_cnt == 0) && (Gimbal_Head_Len(data) == 0)) return;
    if(rx_cnt >= GIMBAL_RX_FRAME_MAX) rx_cnt = 0;
    rx_buf[rx_cnt++] = data;

    /* Sliding window: keep all bytes, including AA/AB/C5 inside payloads.
       Reject only a complete invalid candidate, then scan forward one byte. */
    while(rx_cnt)
    {
        len = Gimbal_Head_Len(rx_buf[0]);
        if(len && (rx_cnt < len)) return;
        if(len && Gimbal_Frame_Valid(rx_buf))
        {
            Gimbal_Dispatch_Frame(rx_buf);
            rx_cnt = 0;
            return;
        }
        if(len) CamComm_Count_Error(Gimbal_Frame_Err_Kind(rx_buf));
        rx_cnt--;
        if(rx_cnt) memmove(rx_buf,rx_buf + 1,rx_cnt);
    }
}

/* The parser is owned by USART3. Mask that interrupt while resetting its
   partial packet from the task; do not race a just-arrived valid byte. */
void Gimbal_Rx_Timeout_Check(void)
{
    taskENTER_CRITICAL();
    if(rx_cnt && (GIMBAL_NOW_MS() - rx_last_ms > GIMBAL_RX_INFRAME_MS))
    {
        rx_cnt = 0;
        CamComm_Count_Error(CAM_ERR_LEN);
    }
    taskEXIT_CRITICAL();
}

/**************************************************************************
函数功能：云台控制任务, 100Hz
说明    ：1) 100Hz 保证舵机 PWM 刷新无抖动, 轨迹/PID 采样周期固定 10ms
          2) 只有计算 + 环形缓冲入队, 没有任何阻塞发送
          3) 链路超时只清标志, 目标保持; 超 3s 缓慢回中
          4) 0x55 以 10Hz、0x56 与 0x59 以 1Hz 入队, 由 TX 中断发出
          5) 本任务是唯一的喂狗点, 卡死则由 IWDG 复位
**************************************************************************/
void Gimbal_Task(void *pvParameters)
{
	u32 lastWakeTime = getSysTickCnt();
	const float dt = 1.0f / (float)RATE_100_HZ;
	u8 i;
	int raw,tgt;
#if !GIMBAL_SERVO_CONTINUOUS
	float step;
#endif

	(void)pvParameters;

	while(1)
	{
		vTaskDelayUntil(&lastWakeTime,F2T(RATE_100_HZ));

		IWDG_Feed();                        /* 本任务活着系统才活着 */
        if(s_pulse_active && GIMBAL_NOW_MS()-s_pulse_tick>=s_pulse_duration)
            Gimbal_Set_Mode(GIMBAL_MODE_STOP);

		/*---- 接收侧健壮性 ----*/
		Gimbal_Rx_Timeout_Check();
		Gimbal_Apply_Vis_Mailbox();
        taskENTER_CRITICAL();
        if(s_hold_request)
        {
            s_hold_request = 0;
            Gimbal_Hold_Current();
        }
        taskEXIT_CRITICAL();

		/*---- 链路超时 ----*/
		if(g_link_online && ((GIMBAL_NOW_MS() - s_last_frame_ms) > GIMBAL_LINK_TIMEOUT_MS))
		{
			Gimbal_Hold_Current();
			g_link_online  = 0;
			g_track_enable = 0;
            s_search_enabled=0;
            if(g_gimbal_mode==GIMBAL_MODE_SEARCH) Gimbal_Set_Mode(GIMBAL_MODE_TRACK);

			/* 视觉伺服: 断链后立即停转(保持当前角度), 速度项清零,
			   下一帧回来时 ISR 会置 s_vis_resume, 滤波器重新起算 */
			s_vis_valid        = 0;
			s_vis_resume       = 1;
#if GIMBAL_SERVO_CONTINUOUS
			/* A three-wire continuous servo has no physical home feedback.
			 * Disarm visual ownership and hold neutral; never perform a fake
			 * multi-second return based on accumulated open-loop angle. */
			s_vis_mode         = 0;
#endif
			s_vis_px_spd[0]    = 0.0f;
			s_vis_px_spd[1]    = 0.0f;
			s_vis_err_lp_last[0] = s_vis_err_lp[0];
			s_vis_err_lp_last[1] = s_vis_err_lp[1];
		}

		/*---- 视觉误差帧(0xAB)的增量式伺服, 先算目标角再走规划器 ----*/
        Gimbal_Search_Update();
		Gimbal_Vis_Update(dt);
		Gimbal_Microstep_Update();

		/*---- 失联超过3s: 位置舵机可回中; 连续舵机保持中位停转 ----*/
#if !GIMBAL_SERVO_CONTINUOUS
		if((!g_link_online) &&
		   ((GIMBAL_NOW_MS() - s_last_frame_ms) > GIMBAL_FAILSAFE_MS) &&
		   (g_gimbal_mode == GIMBAL_MODE_TRACK))
		{
			step = GIMBAL_FAILSAFE_DEG_S * dt;
			for(i = 0;i < GIMBAL_AXIS_NUM;i++)
			{
				if(g_axis[i].cmd_deg > g_axis[i].home_deg + step) g_axis[i].cmd_deg -= step;
				else if(g_axis[i].cmd_deg < g_axis[i].home_deg - step) g_axis[i].cmd_deg += step;
				else g_axis[i].cmd_deg = g_axis[i].home_deg;
			}
		}
#endif

		/*---- 两轴输出 ----*/
		for(i = 0;i < GIMBAL_AXIS_NUM;i++)
		{
			raw = Gimbal_Target_Us(&g_axis[i],i,dt);

			/* 顶到软限位: 置标志并冻结积分 */
			if(raw <= g_axis[i].min_us || raw >= g_axis[i].max_us ||
               (g_gimbal_mode == GIMBAL_MODE_TRACK &&
                (g_axis[i].cmd_deg <= g_axis[i].deg_min ||
                 g_axis[i].cmd_deg >= g_axis[i].deg_max)))
			{
				g_axis[i].at_limit = 1;
				g_axis[i].integral = 0.0f;
			}
			else
			{
				g_axis[i].at_limit = 0;
			}

			tgt = Gimbal_Limiti(raw,g_axis[i].min_us,g_axis[i].max_us);

			/* 斜率限幅, 安全网; 正常情况轨迹规划已经很平滑 */
			if(tgt > g_axis[i].ccr + GIMBAL_SLEW_US)
			{
				tgt = g_axis[i].ccr + GIMBAL_SLEW_US;
			}
			else if(tgt < g_axis[i].ccr - GIMBAL_SLEW_US)
			{
				tgt = g_axis[i].ccr - GIMBAL_SLEW_US;
			}

			g_axis[i].ccr = tgt;
		}

        /* Atomic against UART ISR STOP: an interrupted tick cannot restart PWM. */
        taskENTER_CRITICAL();
        if(g_gimbal_mode==GIMBAL_MODE_STOP) Servo_Output_Enable(0);
        else
        {
            Servo_PWM1 = g_axis[GIMBAL_AXIS_UP].ccr;
            Servo_PWM2 = g_axis[GIMBAL_AXIS_DOWN].ccr;
            Servo_Output_Enable(1);
        }
        taskEXIT_CRITICAL();

		/*---- 上行帧入队, 全部非阻塞 ----*/
		CamComm_Poll_Handshake();            /* 握手请求 <=10ms 内响应 */

		s_tx_div++;
		if((s_tx_div % 10) == 0)  CamComm_Send_Status();   /* 10Hz 0x55 */
        if((s_tx_div % 20) == 0)  CamComm_Send_Observation(); /* 5Hz 0x57 */
		if((s_tx_div % 100) == 0)
		{
			CamComm_Send_Stats();            /* 1Hz  0x56 */
			CamComm_Send_ErrReport();        /* 有错才发 0x59 */
			s_tx_div = 0;
		}
	}
}

#if GIMBAL_DEBUG_PRINT
/**************************************************************************
函数功能：联调打印任务, 1Hz
说明    ：默认编译期关闭(GIMBAL_DEBUG_PRINT=0)。
          打开时也只把文本塞进 LO 环形缓冲, 由 TX 中断发出, 不阻塞。
**************************************************************************/
void Gimbal_Debug_Task(void *pvParameters)
{
	u32 lastWakeTime = getSysTickCnt();
	int up_t,up_a,dn_t,dn_a;

	(void)pvParameters;

	while(1)
	{
		vTaskDelayUntil(&lastWakeTime,F2T(RATE_1_HZ));

		up_t = (int)(g_axis[GIMBAL_AXIS_UP  ].cmd_deg  * 10.0f);
		up_a = (int)(Gimbal_Get_Actual_Deg(GIMBAL_AXIS_UP  ) * 10.0f);
		dn_t = (int)(g_axis[GIMBAL_AXIS_DOWN].cmd_deg  * 10.0f);
		dn_a = (int)(Gimbal_Get_Actual_Deg(GIMBAL_AXIS_DOWN) * 10.0f);

		printf("M%d S%02X V%d.%02d | U %d/%d | D %d/%d\r\n",
		       g_gimbal_mode,
		       Gimbal_Get_Status_Bits(),
		       g_battery_mv / 1000,g_battery_mv % 1000 / 10,
		       up_t,up_a,dn_t,dn_a);
	}
}
#endif
