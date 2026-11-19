#ifndef __GIMBAL_DISPLAY_H
#define __GIMBAL_DISPLAY_H

#include "sys.h"
extern volatile u32 g_oled_refresh_count;

void Gimbal_Display_Init(void);
void Gimbal_Display_Task(void *pvParameters);

#endif
