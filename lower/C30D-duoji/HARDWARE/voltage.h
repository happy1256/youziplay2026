#ifndef __VOLTAGE_H
#define __VOLTAGE_H

#include "sys.h"

/*======================= 电池电压检测 =======================
   采样点: PB0 对应 ADC1_IN8
   分压比: 11 比 1  (按 C30D 底板原理图)
   蜂鸣器: PA8, 高电平响
===========================================================*/
#define VOLTAGE_ADC_CH          ADC_Channel_8
#define VOLTAGE_DIV_RATIO       11.0f     /* 分压比                   */
#define VOLTAGE_ADC_REF         3.3f      /* ADC 参考电压(V)          */
#define VOLTAGE_ADC_FULL        4096.0f   /* 12bit 满量程             */
#define VOLTAGE_CAL             0.99f     /* 分压电阻误差修正         */

/*======================= 欠压显示阈值 =======================*/
/* 0: 电压过低时只显示文字, 禁止蜂鸣报警。 */
#define VOLTAGE_BUZZER_ENABLE   0
#define VOLTAGE_LOW_ON_MV       11000     /* 低于 11.0V 显示过低文字 */
#define VOLTAGE_LOW_OFF_MV      11300     /* 高于 11.3V 才解除, 回差防抖   */
#define VOLTAGE_CRIT_MV         10500     /* 低于 10.5V 危险, 快响         */

#define VOLTAGE_SAMPLE_TOTAL    8         /* 每次采样次数, 软件平均        */

/*======================= 蜂鸣器 =======================*/
#define Buzzer_PORT             GPIOA
#define Buzzer_PIN              GPIO_Pin_8
#define Buzzer                  PAout(8)

/*======================= 对外接口 =======================*/
extern volatile u8  g_low_voltage;    /* 1: 当前欠压             */
extern volatile u16 g_battery_mv;     /* 最近一次电压, 单位 mV   */
extern volatile u32 g_voltage_sample_count;
extern volatile u32 g_voltage_adc_timeouts;
extern volatile u16 g_voltage_last_raw;

void  Voltage_Init(void);
float get_battery_volt(void);         /* 单位V；ADC超时返回-1，不覆盖最近有效值 */
u16   Voltage_Get_Mv(void);           /* 单位 mV, 低通滤波后     */
void  Voltage_Task(void *pvParameters);

#endif
