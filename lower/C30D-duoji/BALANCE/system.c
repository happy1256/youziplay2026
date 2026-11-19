#include "system.h"

/**************************************************************************
函数功能：系统初始化
入口参数：无
返回  值：无
说    明：
  1) 中断优先级分组
  2) 延时/系统节拍, FreeRTOS 需要
  3) USART3 与上位机通信, 115200 8N1, 板载 Type-C
  4) TIM8 CH1 / CH2N 两路舵机 PWM, 50Hz (PC6/PB14, TIM12 已弃用)
  5) 云台初始化并回中
  6) ADC 电池电压检测 + 蜂鸣器
  7) 独立看门狗, 最后打开, 之后必须由 Gimbal_Task 喂狗
**************************************************************************/
void systemInit(void)
{
	/* 中断优先级分组 */
	NVIC_PriorityGroupConfig(NVIC_PriorityGroup_4);

	/* 延时函数初始化, 同时配置 FreeRTOS 的 SysTick */
	delay_init(168);

	/* USART3: PD8(TX)/PD9(RX), 115200 8N1 */
	uart3_init(115200);

	/* 20ms servo pulses; the independent control task still runs at 100Hz. */
	TIM8_SERVO_Init(SERVO_PWM_PERIOD_US-1,168-1);

	/* 云台初始化, 上电输出中位 1500us */
	Gimbal_Init();

	/* 电池电压检测与蜂鸣器 */
	Voltage_Init();

	/* OLED: PD11/DC, PD12/RST, PD13/SDA, PD14/SCL */
	Gimbal_Display_Init();

	/* 看门狗最后打开: 之前的外设初始化如果卡死, 不会每 2.5s 复位一次 */
	IWDG_Init();
}
