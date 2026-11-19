#ifndef __USART_H
#define __USART_H

#include "stdio.h"
#include "stm32f4xx_conf.h"
#include "sys.h"

/* printf 已重定向到 USART3 (板载 Type-C 串口), 不再使用 USART1/USART2 */
#define EN_USART1_RX     0

#endif
