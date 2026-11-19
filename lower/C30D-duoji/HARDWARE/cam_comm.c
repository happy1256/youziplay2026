#include "system.h"
#include "cam_comm.h"

/*======================= 接收计数 =======================*/
volatile u16 g_rx_frames   = 0;
volatile u16 g_rx_errors   = 0;
volatile u16 g_rx_err_head = 0;
volatile u16 g_rx_err_xor  = 0;
volatile u16 g_rx_err_len  = 0;
volatile u16 g_rx_err_uart = 0;

/*======================= HI 队列: 握手/错误 =======================*/
static u8  s_hi_buf[CAM_TX_HI_SIZE];
static volatile u16 s_hi_head = 0;
static volatile u16 s_hi_tail = 0;

/*======================= LO 队列: 状态/统计/调试文本 =======================*/
static u8  s_lo_buf[CAM_TX_LO_SIZE];
static volatile u16 s_lo_head = 0;
static volatile u16 s_lo_tail = 0;

/*======================= 状态机/统计 =======================*/
static volatile u8  s_handshake_req = 0;   /* 1: 有握手请求待发 */
static volatile u8  s_tx_ready      = 0;   /* 1: USART3 已就绪  */
static u8           s_lo_remaining = 0; /* Finish each low-priority frame before HI preemption. */
static u8           s_seq           = 0;   /* 0x55 帧序号       */
static u32          s_start_tick    = 0;   /* 上电tick, 统计用   */

/* 上次已上报的错误计数, 用于"变化才发" */
static u16          s_last_err_sent[4] = {0};

/**************************************************************************
函数功能：临界区保护, 任务和中断里都能用(与FreeRTOS状态无关)
说明    ：USART3 中断优先级 6 高于 configMAX_SYSCALL_INTERRUPT_PRIORITY(5),
          会被 __disable_irq 屏蔽, 所以生产者的写指针更新是安全的
**************************************************************************/
static u32 Cam_Lock(void)
{
	u32 pm = __get_PRIMASK();
	__disable_irq();
	return pm;
}

static void Cam_Unlock(u32 pm)
{
	__set_PRIMASK(pm);
}

/**************************************************************************
函数功能：向环形队列压入一段数据
返回  值：1 成功, 0 长度非法丢弃
说    明：队列满时拒绝整个新帧，保留在途帧和现有队列的完整边界。
**************************************************************************/
static u8 Cam_Push(u8 *ring,volatile u16 *head,volatile u16 *tail,
                   u16 size,const u8 *buf,u16 len)
{
	u16 i;
	u16 h = *head;
	u16 t = *tail;
	u16 used;

	if(len == 0 || len > (u16)(size - 1)) return 0;

	used = (u16)((h + size - t) % size);
	if(used + len > (u16)(size - 1))
	{
		return 0; /* Never truncate a frame already on the wire. */
	}

	for(i = 0;i < len;i++)
	{
		ring[h] = buf[i];
		h = (u16)((h + 1) % size);
	}

	*tail = t;
	*head = h;
	return 1;
}

/**************************************************************************
函数功能：从队列弹出一个字节(仅 USART3 TXE 中断调用, 单一消费者)
返回  值：字节, -1 表示两级队列都空
**************************************************************************/
s16 CamComm_Tx_Pop(void)
{
	u8 b;

	if((s_lo_remaining == 0) && (s_hi_head != s_hi_tail))
	{
		b = s_hi_buf[s_hi_tail];
		s_hi_tail = (u16)((s_hi_tail + 1) % CAM_TX_HI_SIZE);
		return (s16)b;
	}

	if(s_lo_head != s_lo_tail)
	{
		b = s_lo_buf[s_lo_tail];
        if(s_lo_remaining != 0) s_lo_remaining--;
        else if(b == CAM_HEAD_STATUS) s_lo_remaining = CAM_LEN_STATUS - 1;
        else if(b == CAM_HEAD_STATS) s_lo_remaining = CAM_LEN_STATS - 1;
        else if(b == CAM_HEAD_OBSERVATION) s_lo_remaining = CAM_LEN_OBSERVATION - 1;
		s_lo_tail = (u16)((s_lo_tail + 1) % CAM_TX_LO_SIZE);
		return (s16)b;
	}

	return -1;
}

/**************************************************************************
函数功能：入队并启动 TXE 中断
**************************************************************************/
static void Cam_Put_Lo(const u8 *buf,u16 len)
{
	u32 pm;

	if(!s_tx_ready) return;

	pm = Cam_Lock();
	Cam_Push(s_lo_buf,&s_lo_head,&s_lo_tail,CAM_TX_LO_SIZE,buf,len);
	Cam_Unlock(pm);

	USART_ITConfig(USART3,USART_IT_TXE,ENABLE);
}

static void Cam_Put_Hi(const u8 *buf,u16 len)
{
	u32 pm;

	if(!s_tx_ready) return;

	pm = Cam_Lock();
	Cam_Push(s_hi_buf,&s_hi_head,&s_hi_tail,CAM_TX_HI_SIZE,buf,len);
	Cam_Unlock(pm);

	USART_ITConfig(USART3,USART_IT_TXE,ENABLE);
}

/**************************************************************************
函数功能：单字节入队, 给 printf 的 fputc 用
**************************************************************************/
void CamComm_Tx_Push_Byte(u8 b)
{
	Cam_Put_Lo(&b,1);
}

/**************************************************************************
函数功能：组帧并发送
入口参数：head 帧头, body 负载(不含帧头), blen 负载长度, tail 帧尾
说    明：XOR = 负载所有字节异或(即"帧头之后 到 XOR 之前")
**************************************************************************/
static void Cam_Send(u8 head,const u8 *body,u8 blen,u8 tail,u8 hi)
{
	u8 f[CAM_LEN_OBSERVATION];
	u8 i,x = 0;

	if((u16)blen + 3 > (u16)sizeof(f)) return;

	f[0] = head;
	for(i = 0;i < blen;i++)
	{
		f[1+i] = body[i];
		x ^= body[i];
	}
	f[1+blen] = x;
	f[2+blen] = tail;

	if(hi) Cam_Put_Hi(f,(u16)(blen + 3));
	else   Cam_Put_Lo(f,(u16)(blen + 3));
}

/**************************************************************************
函数功能：0x58 握手版本帧
帧格式  ：0x58 | maj | min | proto | caps | batH | batL | XOR | 0x5C   (9字节)
**************************************************************************/
void CamComm_Send_Hello(void)
{
	u8  b[6];
	u16 mv = g_battery_mv;

	b[0] = CAM_FW_VER_MAJOR;
	b[1] = CAM_FW_VER_MINOR;
	b[2] = CAM_PROTO_VER;
	b[3] = CAM_CAPS_ALL;
	b[4] = (u8)(mv >> 8);
	b[5] = (u8)(mv & 0xFF);

	Cam_Send(CAM_HEAD_HELLO,b,6,CAM_TAIL_5C,1);
}

/**************************************************************************
函数功能：0x55 状态帧 (10Hz)
帧格式  ：0x55 | seq | mode | pan i16 | tilt i16 | panUS u16 | tiltUS u16
          | status | batH | batL | XOR | 0xBB            (16字节)
          角度单位 0.01度, 脉宽单位 us, 电压单位 mV
**************************************************************************/
void CamComm_Send_Status(void)
{
	u8  b[13];
	u16 mv = g_battery_mv;
	float pa = Gimbal_Get_Actual_Deg(GIMBAL_AXIS_UP  );
	float ta = Gimbal_Get_Actual_Deg(GIMBAL_AXIS_DOWN);
	s16   pi = (s16)(pa * 100.0f);
	s16   ti = (s16)(ta * 100.0f);
	u16   pu = Servo_Output_Enabled() ? (u16)g_axis[GIMBAL_AXIS_UP].ccr : 0;
	u16   tu = Servo_Output_Enabled() ? (u16)g_axis[GIMBAL_AXIS_DOWN].ccr : 0;

	b[0]  = s_seq++;
	b[1]  = g_gimbal_mode;
	b[2]  = (u8)((u16)pi >> 8);
	b[3]  = (u8)((u16)pi & 0xFF);
	b[4]  = (u8)((u16)ti >> 8);
	b[5]  = (u8)((u16)ti & 0xFF);
	b[6]  = (u8)(pu >> 8);
	b[7]  = (u8)(pu & 0xFF);
	b[8]  = (u8)(tu >> 8);
	b[9]  = (u8)(tu & 0xFF);
	b[10] = Gimbal_Get_Status_Bits();
	b[11] = (u8)(mv >> 8);
	b[12] = (u8)(mv & 0xFF);

	Cam_Send(CAM_HEAD_STATUS,b,13,CAM_TAIL_BB,0);
}

/**************************************************************************
函数功能：0x56 统计帧 (1Hz)
帧格式  ：0x56 | uptime u32 | rx_frames u16 | rx_errors u16 | status | XOR
          | 0xBB            共 12 字节
**************************************************************************/
static void Cam_Observation_Put16(u8 *body,u8 *pos,u16 value)
{
    body[(*pos)++] = (u8)(value >> 8);
    body[(*pos)++] = (u8)value;
}

/* 57 + schema/seq/flags/conf/age + 2x22-byte axes + battery/rx/error/mode/status
 * + XOR + BB = 61 bytes. Sensor availability bits remain zero for 3-wire PWM.
 */
void CamComm_Send_Observation(void)
{
    GimbalObservation s;
    u8 body[CAM_LEN_OBSERVATION - 3];
    u8 pos = 0,i;
    Gimbal_Get_Observation(&s);
    body[pos++] = 1;
    body[pos++] = s_seq;
    body[pos++] = s.flags;
    body[pos++] = s.confidence;
    Cam_Observation_Put16(body,&pos,s.visual_age_ms);
    for(i = 0;i < GIMBAL_AXIS_NUM;i++)
    {
        const GimbalAxisObservation *a = &s.axis[i];
        Cam_Observation_Put16(body,&pos,(u16)a->cmd_cdeg);
        Cam_Observation_Put16(body,&pos,(u16)a->plan_cdeg);
        Cam_Observation_Put16(body,&pos,(u16)a->estimate_cdeg);
        Cam_Observation_Put16(body,&pos,a->pwm_us);
        Cam_Observation_Put16(body,&pos,(u16)a->plan_dps10);
        Cam_Observation_Put16(body,&pos,(u16)a->error_px);
        Cam_Observation_Put16(body,&pos,a->kp100);
        Cam_Observation_Put16(body,&pos,a->ki100);
        Cam_Observation_Put16(body,&pos,a->kd100);
        Cam_Observation_Put16(body,&pos,(u16)a->min_cdeg);
        Cam_Observation_Put16(body,&pos,(u16)a->max_cdeg);
    }
    Cam_Observation_Put16(body,&pos,s.battery_mv);
    Cam_Observation_Put16(body,&pos,s.rx_frames);
    Cam_Observation_Put16(body,&pos,s.rx_errors);
    body[pos++] = s.mode;
    body[pos++] = s.status;
    Cam_Send(CAM_HEAD_OBSERVATION,body,pos,CAM_TAIL_BB,0);
}

void CamComm_Send_Stats(void)
{
	u8 b[9];
	u32 up = (getSysTickCnt() - s_start_tick) / 1000;

	b[0] = (u8)(up >> 24);
	b[1] = (u8)(up >> 16);
	b[2] = (u8)(up >> 8);
	b[3] = (u8)(up);
	b[4] = (u8)(g_rx_frames >> 8);
	b[5] = (u8)(g_rx_frames & 0xFF);
	b[6] = (u8)(g_rx_errors >> 8);
	b[7] = (u8)(g_rx_errors & 0xFF);
	b[8] = Gimbal_Get_Status_Bits();

	Cam_Send(CAM_HEAD_STATS,b,9,CAM_TAIL_BB,0);
}

/**************************************************************************
函数功能：0x59 错误细分帧, 1Hz 轮询, 有变化才发
帧格式  ：0x59 | mask | count1 u16 | count2 u16 | count3 u16 | count4 u16
          | XOR | 0xBB        共 12 字节
          mask   bit0 帧头错 / bit1 XOR错 / bit2 长度或超时错 / bit3 串口错
          countN 对应类型的累计次数(只对 mask 置位的类型有意义)
说    明：一次性把所有发生变化的类型都上报, 不再"一次只报一类",
          上位机可以立刻看到完整错误画像, 不用等下一轮
**************************************************************************/
void CamComm_Send_ErrReport(void)
{
	u16 cur[4];
	u8  b[11];
	u8  mask = 0;
	u8  i,k = 1;

	cur[0] = g_rx_err_head;
	cur[1] = g_rx_err_xor;
	cur[2] = g_rx_err_len;
	cur[3] = g_rx_err_uart;

	for(i = 0;i < 4;i++)
	{
		if(cur[i] != s_last_err_sent[i])
		{
			s_last_err_sent[i] = cur[i];
			mask |= (u8)(1 << i);
		}
	}

	if(mask == 0) return;     /* 无新错误, 不发 */

	b[0] = mask;
	for(i = 0;i < 4;i++)
	{
		b[k++] = (u8)(cur[i] >> 8);
		b[k++] = (u8)(cur[i] & 0xFF);
	}

	Cam_Send(CAM_HEAD_ERROR,b,9,CAM_TAIL_BB,1);
}

/**************************************************************************
函数功能：握手请求置位(可在中断里调用, 只写标志不组帧)
**************************************************************************/
void CamComm_Request_Handshake(void)
{
	s_handshake_req = 1;
}

/**************************************************************************
函数功能：由 Gimbal_Task 每个周期调用, 有请求就立即发 0x58
说    明：100Hz 任务里最迟 10ms 内发出, 满足 <=50ms 要求
**************************************************************************/
void CamComm_Poll_Handshake(void)
{
	if(s_handshake_req)
	{
		s_handshake_req = 0;
		CamComm_Send_Hello();
	}
}

/**************************************************************************
函数功能：接收帧/错误计数
**************************************************************************/
void CamComm_Count_Frame(void)
{
	u32 pm = Cam_Lock();
	g_rx_frames++;
	Cam_Unlock(pm);
}

void CamComm_Count_Error(u8 kind)
{
	u32 pm = Cam_Lock();
	g_rx_errors++;

	switch(kind)
	{
		case CAM_ERR_HEAD: g_rx_err_head++; break;
		case CAM_ERR_XOR:  g_rx_err_xor++;  break;
		case CAM_ERR_LEN:  g_rx_err_len++;  break;
		case CAM_ERR_UART: g_rx_err_uart++; break;
		default: break;
	}
	Cam_Unlock(pm);
}

/**************************************************************************
函数功能：上行通信初始化
**************************************************************************/
void CamComm_Init(void)
{
	u8 i;

	s_hi_head = s_hi_tail = 0;
	s_lo_head = s_lo_tail = 0;

	s_handshake_req = 0;
    s_lo_remaining = 0;
	s_seq           = 0;
	s_start_tick    = getSysTickCnt();

	g_rx_frames    = 0;
	g_rx_errors    = 0;
	g_rx_err_head  = 0;
	g_rx_err_xor   = 0;
	g_rx_err_len   = 0;
	g_rx_err_uart  = 0;

	for(i = 0;i < 4;i++) s_last_err_sent[i] = 0;

	s_tx_ready = 1;    /* 之后 printf 才真正入队 */
}
