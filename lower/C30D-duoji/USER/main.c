#include "system.h"

/*================= 任务优先级与堆栈 =================*/
#define GIMBAL_TASK_PRIO     4      /* 云台控制最高, 保证 100Hz 控制节拍 */
#define GIMBAL_STK_SIZE      512    /* 新增轨迹规划浮点运算, 提高余量      */
#define VOLTAGE_TASK_PRIO    3      /* 电压监测                            */
#define VOLTAGE_STK_SIZE     192
#define DISPLAY_TASK_PRIO    2      /* OLED 电压/PWM/链路状态显示         */
#define DISPLAY_STK_SIZE     256
#define DEBUG_TASK_PRIO      2      /* 串口打印, 最低                      */
#define DEBUG_STK_SIZE       192

int main(void)
{
	systemInit();   /* 中断分组 / SysTick / USART3 / TIM8 PWM / 云台 / 电压 / 看门狗 */

	/* 云台控制任务, 100Hz: 轨迹规划 + 双轴输出 + 上行帧入队 */
	xTaskCreate((TaskFunction_t)Gimbal_Task,
	            (const char    *)"gimbal",
	            (uint16_t       )GIMBAL_STK_SIZE,
	            (void          *)NULL,
	            (UBaseType_t    )GIMBAL_TASK_PRIO,
	            (TaskHandle_t  *)NULL);

	/* 电池电压监测任务, 20Hz */
	xTaskCreate((TaskFunction_t)Voltage_Task,
	            (const char    *)"volt",
	            (uint16_t       )VOLTAGE_STK_SIZE,
	            (void          *)NULL,
	            (UBaseType_t    )VOLTAGE_TASK_PRIO,
	            (TaskHandle_t  *)NULL);

	/* OLED 实时显示, 5Hz: 电池电压 + PWM/占空比 + UART3/跟踪状态 */
	xTaskCreate((TaskFunction_t)Gimbal_Display_Task,
	            (const char    *)"oled",
	            (uint16_t       )DISPLAY_STK_SIZE,
	            (void          *)NULL,
	            (UBaseType_t    )DISPLAY_TASK_PRIO,
	            (TaskHandle_t  *)NULL);

#if GIMBAL_DEBUG_PRINT
	/* ASCII 调试行任务, 1Hz, 默认编译期关闭 */
	xTaskCreate((TaskFunction_t)Gimbal_Debug_Task,
	            (const char    *)"gdbg",
	            (uint16_t       )DEBUG_STK_SIZE,
	            (void          *)NULL,
	            (UBaseType_t    )DEBUG_TASK_PRIO,
	            (TaskHandle_t  *)NULL);
#endif

	vTaskStartScheduler();   /* 开启任务调度 */

	while(1);                /* 正常情况下不会执行到这里 */
}

/*================= FreeRTOS 钩子函数 =================*/
/* 栈溢出钩子: configCHECK_FOR_STACK_OVERFLOW = 2 时由内核调用 */
void vApplicationStackOverflowHook(TaskHandle_t xTask, char *pcTaskName)
{
	(void)xTask;
	(void)pcTaskName;
	while(1);        /* 此处禁止 printf, 打扰调度且可能死锁 */
}

/* 内存申请失败钩子: configUSE_MALLOC_FAILED_HOOK = 1 时由内核调用 */
void vApplicationMallocFailedHook(void)
{
	while(1);
}
