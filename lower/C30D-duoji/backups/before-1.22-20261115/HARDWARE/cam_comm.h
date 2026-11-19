#ifndef __CAM_COMM_H
#define __CAM_COMM_H

#include "sys.h"

/*==================================================================
  cam_comm: 与香橙派上位机的上行二进制通信 + 非阻塞发送
  ------------------------------------------------------------------
  设计要点:
  1) 下行协议三种, 都在 gimbal.c 里解析, 本模块只负责"发":
     - 0xAA 8字节  绝对角度跟踪帧 (旧, 保持字节级不变)
     - 0xAB 10字节 视觉像素误差帧 (新, 与 0xAA 并存)
     - 0xC5 10字节 调试/标定帧   (旧, 保持字节级不变)
  2) 上行帧: 0x55 状态 / 0x56 统计 / 0x58 握手 / 0x59 错误细分
  3) 发送走两个环形缓冲 + USART3 TXE 中断, 任何地方都不阻塞
     - HI 队列: 0x58 握手帧、0x59 错误帧, 满时覆盖最旧
     - LO 队列: 0x55 状态帧、0x56 统计帧、printf 调试文本, 满时覆盖最旧
  4) 帧内 XOR 一律为"帧头之后 到 XOR 之前"所有字节异或
==================================================================*/

/*======================= 固件/协议版本 =======================*/
#define CAM_FW_VER_MAJOR        1       /* 固件主版本   */
#define CAM_FW_VER_MINOR        21      /* 1.21: latest-frame mailbox, angular hysteresis, S-curve motion */
#define CAM_PROTO_VER           2       /* 上位机协议版本(0xAB 为向后兼容扩展) */

/*======================= caps 能力位 =======================
   bit0 支持 0x55 状态帧
   bit1 支持 0x56 统计帧
   bit2 支持梯形/S曲线轨迹参数下发 (0xC5 cmd=0x11)
   bit3 支持角度死区参数           (0xC5 cmd=0x12)
   bit4 支持上电自检可跳过         (0xC5 cmd=0x13)
   bit5 每度脉宽可在线设定(cmd=0x14): 已实现, 但为保持上位机兼容暂不置位
   bit6 支持 0xAB 视觉像素误差帧(下位机做增量式伺服)
   bit7 保留, 恒为 0
============================================================*/
#define CAM_CAP_STATUS_FRAME    0x01
#define CAM_CAP_STATS_FRAME     0x02
#define CAM_CAP_TRAJ_PARAM      0x04
#define CAM_CAP_DEADZONE        0x08
#define CAM_CAP_SKIP_SELFTEST   0x10
#define CAM_CAP_ERRF_FRAME      0x40
#define CAM_CAP_OBSERVATION     0x80

#define CAM_CAPS_ALL            (CAM_CAP_STATUS_FRAME | CAM_CAP_STATS_FRAME | \
                                 CAM_CAP_TRAJ_PARAM  | CAM_CAP_DEADZONE    | \
                                 CAM_CAP_SKIP_SELFTEST | CAM_CAP_ERRF_FRAME | CAM_CAP_OBSERVATION)

/*======================= 帧头/帧尾 =======================*/
#define CAM_HEAD_TRACK          0xAA    /* 下行 绝对角度跟踪帧(旧)  */
#define CAM_HEAD_ERRF           0xAB    /* 下行 视觉像素误差帧(新)  */
#define CAM_HEAD_CMD            0xC5    /* 下行调试/标定帧 */
#define CAM_HEAD_HELLO          0x58    /* 上行 握手版本帧 */
#define CAM_HEAD_STATUS         0x55    /* 上行 状态帧     */
#define CAM_HEAD_STATS          0x56    /* 上行 统计帧     */
#define CAM_HEAD_ERROR          0x59    /* 上行 错误细分帧 */
#define CAM_HEAD_OBSERVATION    0x57    /* 上行 双轴指令/估算/控制参数 */

#define CAM_TAIL_5C             0x5C    /* 0x58 帧尾 */
#define CAM_TAIL_BB             0xBB    /* 0x55/0x56/0x59 帧尾 */

/*======================= 帧长 =======================*/
#define CAM_LEN_TRACK           8       /* 0xAA 绝对角度帧     */
#define CAM_LEN_ERRF            10      /* 0xAB 视觉误差帧     */
#define CAM_LEN_CMD             10      /* 0xC5 调试帧         */
#define CAM_LEN_HELLO           9
#define CAM_LEN_STATUS          16
#define CAM_LEN_STATS           12
#define CAM_LEN_ERROR           12
#define CAM_LEN_OBSERVATION     61

/*======================= 接收错误分类(0x59 mask 位) =======================*/
#define CAM_ERR_HEAD            0x01    /* 帧头错/帧内出现新帧头 */
#define CAM_ERR_XOR             0x02    /* XOR 校验错            */
#define CAM_ERR_LEN             0x03    /* 长度错/帧内超时       */
#define CAM_ERR_UART            0x04    /* 串口 ORE/FE/NE/PE     */

/*======================= 缓冲尺寸 =======================*/
#define CAM_TX_HI_SIZE          192     /* 握手/错误帧, 满时覆盖最旧 */
#define CAM_TX_LO_SIZE          768     /* 状态/统计/printf 文本     */

/*======================= 接收统计 =======================*/
extern volatile u16 g_rx_frames;        /* 收到并校验通过的帧数 */
extern volatile u16 g_rx_errors;        /* 接收错误总数         */
extern volatile u16 g_rx_err_head;      /* 分类: 帧头/同步错    */
extern volatile u16 g_rx_err_xor;       /* 分类: 校验错         */
extern volatile u16 g_rx_err_len;       /* 分类: 长度/超时错    */
extern volatile u16 g_rx_err_uart;      /* 分类: 串口硬件错误   */

/*======================= 对外接口 =======================*/
void CamComm_Init(void);

/* 握手: 中断/任务里只置请求标志, 由 Gimbal_Task 统一组帧发送(<=10ms) */
void CamComm_Request_Handshake(void);
void CamComm_Poll_Handshake(void);

/* 上行帧, 均由 Gimbal_Task 周期性调用, 内部只入队不阻塞 */
void CamComm_Send_Hello(void);          /* 0x58 进 HI 队列 */
void CamComm_Send_Status(void);         /* 0x55 进 LO 队列 */
void CamComm_Send_Observation(void);    /* 0x57, schema1, 5Hz, LO queue */
void CamComm_Send_Stats(void);          /* 0x56 进 LO 队列 */
void CamComm_Send_ErrReport(void);      /* 0x59, 有变化才发, 进 HI 队列 */

/* 调试文本(printf 重定向用), 进 LO 队列 */
void CamComm_Tx_Push_Byte(u8 b);

/* 供 USART3 TXE 中断调用 */
s16  CamComm_Tx_Pop(void);              /* 返回 -1 表示两级队列都空 */

/* 接收计数 */
void CamComm_Count_Frame(void);
void CamComm_Count_Error(u8 kind);

#endif
