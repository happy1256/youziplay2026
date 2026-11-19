#include "sys.h"  

//用于调试的系统变量
DEBUG_t debug;

//输入版本参数,返回版本信息函数
const uint8_t* getSW_Ver(SOFTWARE_VERSION ver)
{
	switch( ver )
	{
		case V1_00: return (const uint8_t *)"V1.00";
		default: break;
		//待定后续版本.
	}
	
	return (const uint8_t *)"unknown";
}

const uint8_t* getHW_Ver(HARDWARE_VERSION ver)
{
	switch( ver )
	{
		case V1_0: return (const uint8_t *)"V1.0";
		case V1_1: return (const uint8_t *)"V1.1";
		default: break;
		//待定后续版本.
	}
	
	return (const uint8_t *)"unknown";
}


//系统级变量初始化
//设置软硬件版本信息.硬件版本由硬件初始化后才能确定.
void SYS_VAL_t_Init(SYS_VAL_t* p)
{
	//当前软件版本
	p->SoftWare_Ver = V1_00;
	
	p->HardWare_Ver = HW_NONE;//待硬件初始化后确定
	
	p->Time_count = 0;
	p->HardWare_charger = 0;
	p->SecurityLevel = 1; //系统安全等级,默认设置1.不带命令丢失保护
	p->LED_delay = 1; //系统状态指示灯闪烁间隔,单位 ms
}

//执行 WFI 指令(等待中断, 低功耗)
//Arm Compiler 6(armclang)不支持原 __asm 函数体写法, 统一改用 CMSIS 内在函数
void WFI_SET(void)
{
	__WFI();
}
//关闭所有中断(但是不包括fault和NMI中断)
void INTX_DISABLE(void)
{
	__disable_irq();
}
//开启所有中断
void INTX_ENABLE(void)
{
	__enable_irq();
}
//设置栈顶地址
//addr:栈顶地址
void MSR_MSP(u32 addr)
{
	__set_MSP(addr);
}
















