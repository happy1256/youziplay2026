#ifndef __USARTX_H
#define __USARTX_H

#include "sys.h"

/*-------------------------------------------------------------
 USART3 (PD8=TX / PD9=RX) 与香橙派上位机通信
 USART3_USE_IDLE_DMA:
   0 -> 普通 RXNE 中断收包(默认, 简单可靠, 20~50Hz 指令足够)
   1 -> IDLE + DMA 收包(指令频率高/需要减轻CPU中断负担时使用)

 发送: 全部改为 TXE 中断 + cam_comm 环形缓冲, 任何调用都不会阻塞。
       usart3_send / usart3_send_buf 保留名字, 但语义已变为"入队"。
-------------------------------------------------------------*/
#define USART3_USE_IDLE_DMA     0
#define USART3_DMA_BUF_SIZE     64

void uart3_init(u32 bound);

/* 非阻塞发送(只入队, 由 TXE 中断发出) */
void usart3_send(u8 data);
void usart3_send_buf(const u8 *buf,u16 len);

/* 阻塞发送(仅上电初始化阶段可用, 任务里禁止调用) */
void usart3_send_blocking(const u8 *buf,u16 len);

#endif
