#include "system.h"
#include "iwdg.h"

/**************************************************************************
函数功能：独立看门狗初始化
入口参数：无
返回  值：无
说    明：LSI 约 32kHz, 分频 64, 重装 1250
          超时时间 = 64 * 1250 / 32000 ≈ 2.5s
**************************************************************************/
void IWDG_Init(void)
{
#if IWDG_ENABLE && (!IWDG_DEBUG_FREEZE)
	/* IWDG 使用 LSI, 先确保 LSI 已打开 */
	RCC_LSICmd(ENABLE);
	while(RCC_GetFlagStatus(RCC_FLAG_LSIRDY) == RESET);

	IWDG_WriteAccessCmd(IWDG_WriteAccess_Enable);
	IWDG_SetPrescaler(IWDG_PRESCALER);
	IWDG_SetReload(IWDG_RELOAD);
	IWDG_ReloadCounter();      /* 先喂一次, 装载初值 */

	IWDG_Enable();             /* 启动后无法关闭 */

	/* 调试器把内核暂停(halt)时冻结 IWDG, 否则芯片会在 2.5s 后自己复位,
	   导致 ST-Link 报 No target connected / Flash Download failed。
	   正常运行时不受影响, 看门狗照常工作。 */
	DBGMCU->APB1FZ |= DBGMCU_APB1_FZ_DBG_IWDG_STOP;
#endif
}

/**************************************************************************
函数功能：喂狗
说    明：只允许在 Gimbal_Task 里调用, 保证 100Hz 任务活着系统才活着
**************************************************************************/
void IWDG_Feed(void)
{
#if IWDG_ENABLE && (!IWDG_DEBUG_FREEZE)
	IWDG_ReloadCounter();
#endif
}
