#ifndef __IWDG_H
#define __IWDG_H

#include "sys.h"

/*==================================================================
  独立看门狗 IWDG
  ------------------------------------------------------------------
  时钟源: LSI 约 32kHz(内部RC), 不受主时钟影响
  分频 64, 重装 1250 -> 超时约 64 * 1250 / 32000 = 2.5s
  只允许 Gimbal_Task(100Hz) 喂狗; 任务卡死 -> 2.5s 后复位,
  避免舵机保持最后角度僵死。
  注意: 调试断点会停喂 -> 调试时可用 IWDG_DEBUG_FREEZE 临时关掉。
==================================================================*/
#define IWDG_ENABLE          1        /* 1: 打开看门狗 0: 关闭 */
#define IWDG_DEBUG_FREEZE    0        /* 1: 调试时关闭(不推荐长期) */

#define IWDG_PRESCALER       IWDG_Prescaler_64
#define IWDG_RELOAD          1250

void IWDG_Init(void);
void IWDG_Feed(void);

#endif
