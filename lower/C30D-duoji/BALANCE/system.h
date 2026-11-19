#ifndef __SYSTEM_H
#define __SYSTEM_H

/*================= FreeRTOS =================*/
#include "FreeRTOSConfig.h"
#include "FreeRTOS.h"
#include "task.h"
#include "queue.h"
#include "timers.h"
#include "semphr.h"

/*================= 底层/外设 =================*/
#include "stm32f4xx.h"
#include "sys.h"
#include "delay.h"
#include "usart.h"        /* printf 重定向(USART3, 非阻塞) */
#include "usartx.h"       /* USART3 收发                    */
#include "timer.h"        /* TIM8/TIM12 两路舵机 PWM        */
#include "cam_comm.h"     /* 上行星形缓冲与 0x55~0x59 组帧  */
#include "gimbal.h"       /* 两轴云台控制                   */
#include "voltage.h"      /* 电池电压检测 + 蜂鸣器          */
#include "oled.h"         /* 128x64 OLED (PD11~PD14)        */
#include "gimbal_display.h" /* 电压/PWM/链路实时显示         */
#include "iwdg.h"         /* 独立看门狗                     */

/*================= C库 =================*/
#include <stdio.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <math.h>
#include "stdarg.h"

/*================= 任务节拍宏 =================*/
#define RATE_1_HZ        1
#define RATE_2_HZ        2
#define RATE_5_HZ        5
#define RATE_10_HZ       10
#define RATE_20_HZ       20
#define RATE_25_HZ       25
#define RATE_50_HZ       50
#define RATE_100_HZ      100
#define RATE_200_HZ      200
#define RATE_250_HZ      250
#define RATE_500_HZ      500
#define RATE_1000_HZ     1000

void systemInit(void);

#endif
