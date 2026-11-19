#include "system.h"
#include "voltage.h"

/*================= 全局状态 =================*/
volatile u8  g_low_voltage = 0;
volatile u16 g_battery_mv  = 0;
volatile u32 g_voltage_sample_count = 0;
volatile u32 g_voltage_adc_timeouts = 0;
volatile u16 g_voltage_last_raw = 0;

static float s_volt_filt = 0.0f;     /* 一阶低通后的电压(V) */
static u8    s_first     = 1;

/**************************************************************************
函数功能：ADC1 + PB0 初始化, 用于电池电压采样
说明    ：PB0 对应 ADC1_IN8, 12bit, 单次软件触发
          ADCCLK = PCLK2/6 = 84/6 = 14MHz, 低于 36MHz 上限
**************************************************************************/
static void Voltage_Adc_Init(void)
{
	GPIO_InitTypeDef       GPIO_InitStructure;
	ADC_CommonInitTypeDef  ADC_CommonInitStructure;
	ADC_InitTypeDef        ADC_InitStructure;

	RCC_AHB1PeriphClockCmd(RCC_AHB1Periph_GPIOB,ENABLE);
	RCC_APB2PeriphClockCmd(RCC_APB2Periph_ADC1 ,ENABLE);
	GPIO_StructInit(&GPIO_InitStructure);

	GPIO_InitStructure.GPIO_Pin  = GPIO_Pin_0;
	GPIO_InitStructure.GPIO_Mode = GPIO_Mode_AN;
	GPIO_InitStructure.GPIO_PuPd = GPIO_PuPd_NOPULL;
	GPIO_Init(GPIOB,&GPIO_InitStructure);

	RCC_APB2PeriphResetCmd(RCC_APB2Periph_ADC1,ENABLE);
	RCC_APB2PeriphResetCmd(RCC_APB2Periph_ADC1,DISABLE);

	ADC_CommonStructInit(&ADC_CommonInitStructure);
	ADC_CommonInitStructure.ADC_Mode             = ADC_Mode_Independent;
	ADC_CommonInitStructure.ADC_TwoSamplingDelay = ADC_TwoSamplingDelay_5Cycles;
	ADC_CommonInitStructure.ADC_DMAAccessMode    = ADC_DMAAccessMode_Disabled;
	ADC_CommonInitStructure.ADC_Prescaler        = ADC_Prescaler_Div6;
	ADC_CommonInit(&ADC_CommonInitStructure);

	ADC_StructInit(&ADC_InitStructure);
	ADC_InitStructure.ADC_Resolution           = ADC_Resolution_12b;
	ADC_InitStructure.ADC_ScanConvMode         = DISABLE;
	ADC_InitStructure.ADC_ContinuousConvMode   = DISABLE;
	ADC_InitStructure.ADC_ExternalTrigConvEdge = ADC_ExternalTrigConvEdge_None;
	ADC_InitStructure.ADC_ExternalTrigConv     = ADC_ExternalTrigConv_T1_CC1;
	ADC_InitStructure.ADC_DataAlign            = ADC_DataAlign_Right;
	ADC_InitStructure.ADC_NbrOfConversion      = 1;
	ADC_Init(ADC1,&ADC_InitStructure);

	ADC_Cmd(ADC1,ENABLE);
}

/**************************************************************************
函数功能：单次采样, 带超时保护, 避免 ADC 异常时任务卡死
**************************************************************************/
static u8 Voltage_Adc_Once(u16 *value)
{
	u32 timeout = 5000;

	ADC_RegularChannelConfig(ADC1,VOLTAGE_ADC_CH,1,ADC_SampleTime_480Cycles);
	ADC_ClearFlag(ADC1,ADC_FLAG_EOC|ADC_FLAG_OVR);
	ADC_SoftwareStartConv(ADC1);

	while(ADC_GetFlagStatus(ADC1,ADC_FLAG_EOC) == RESET)
	{
		if(--timeout == 0)
        {
            g_voltage_adc_timeouts++;
            return 0;
        }
	}

	*value=ADC_GetConversionValue(ADC1);
    g_voltage_last_raw=*value;
    return 1;
}

/**************************************************************************
函数功能：读取一次电压, 单位 V
说明    ：连续采样 8 次, 去掉最大最小各一个后取平均
**************************************************************************/
float get_battery_volt(void)
{
	u16 buf[VOLTAGE_SAMPLE_TOTAL];
	u16 tmp;
	u8  i,j;
	u32 sum = 0;

	for(i = 0;i < VOLTAGE_SAMPLE_TOTAL;i++)
        if(!Voltage_Adc_Once(&buf[i])) return -1.0f;

	for(i = 0;i < VOLTAGE_SAMPLE_TOTAL - 1;i++)
	{
		for(j = 0;j < VOLTAGE_SAMPLE_TOTAL - 1 - i;j++)
		{
			if(buf[j] > buf[j+1])
			{
				tmp      = buf[j];
				buf[j]   = buf[j+1];
				buf[j+1] = tmp;
			}
		}
	}

	for(i = 1;i < VOLTAGE_SAMPLE_TOTAL - 1;i++) sum += buf[i];

	return (float)sum / (float)(VOLTAGE_SAMPLE_TOTAL - 2)
	       * VOLTAGE_ADC_REF * VOLTAGE_DIV_RATIO * VOLTAGE_CAL / VOLTAGE_ADC_FULL;
}

/**************************************************************************
函数功能：取低通滤波后的电压, 单位 mV
**************************************************************************/
u16 Voltage_Get_Mv(void)
{
	return g_battery_mv;
}

/**************************************************************************
函数功能：电压检测初始化, PB0 采样 + PA8 蜂鸣器
**************************************************************************/
void Voltage_Init(void)
{
	GPIO_InitTypeDef GPIO_InitStructure;
	GPIO_StructInit(&GPIO_InitStructure);

	/* PA8 蜂鸣器: 推挽输出, 上电静音 */
	RCC_AHB1PeriphClockCmd(RCC_AHB1Periph_GPIOA,ENABLE);
	GPIO_InitStructure.GPIO_Pin   = Buzzer_PIN;
	GPIO_InitStructure.GPIO_Mode  = GPIO_Mode_OUT;
	GPIO_InitStructure.GPIO_OType = GPIO_OType_PP;
	GPIO_InitStructure.GPIO_Speed = GPIO_Speed_100MHz;
	GPIO_InitStructure.GPIO_PuPd  = GPIO_PuPd_UP;
	GPIO_Init(Buzzer_PORT,&GPIO_InitStructure);
	Buzzer = 0;

	Voltage_Adc_Init();

	s_volt_filt   = 0.0f;
	s_first       = 1;
	g_low_voltage = 0;
	g_battery_mv  = 0;
    g_voltage_sample_count=0;
    g_voltage_adc_timeouts=0;
    g_voltage_last_raw=0;
}

/**************************************************************************
函数功能：电压监测任务, 20Hz
说明    ：1) 电压低于 11.0V 起报, 高于 11.3V 才解除, 回差防抖
          2) 本版关闭蜂鸣报警, 低压仅在 OLED 显示文字和电压
          3) 一阶低通加极值剔除, 避免舵机启动瞬间跌落误报
**************************************************************************/
void Voltage_Task(void *pvParameters)
{
#if VOLTAGE_BUZZER_ENABLE
	u32 beep_tick    = 0;
	u32 now,period,on,phase;
#endif
	u16 mv;
	float v;

	(void)pvParameters;

	while(1)
	{
		/* Always block for one sample interval, including ADC failure/overrun.
         * A catch-up loop at higher priority must never starve the OLED task. */
        vTaskDelay(F2T(RATE_20_HZ));

		v = get_battery_volt();
        if(v<0.0f) { Buzzer=0;continue; } /* Keep last valid voltage on timeout. */
        g_voltage_sample_count++;

		if(s_first)
		{
			s_volt_filt = v;      /* 首次直接取实测值 */
			s_first     = 0;
		}
		else
		{
			s_volt_filt += 0.2f * (v - s_volt_filt);
		}

		mv           = (u16)(s_volt_filt * 1000.0f);
		g_battery_mv = mv;

		/* 欠压判定, 带回差 */
		if(g_low_voltage == 0)
		{
			if(mv < VOLTAGE_LOW_ON_MV)
			{
				g_low_voltage = 1;
#if VOLTAGE_BUZZER_ENABLE
				beep_tick     = getSysTickCnt() - 1000;
#endif
			}
		}
		else
		{
			if(mv > VOLTAGE_LOW_OFF_MV) g_low_voltage = 0;
		}

		/* User request: compile out low-voltage audible alarm. */
#if VOLTAGE_BUZZER_ENABLE
		/* 蜂鸣器输出 */
		if(g_low_voltage == 0)
		{
			Buzzer = 0;
			continue;
		}

		now    = getSysTickCnt();
		period = (mv < VOLTAGE_CRIT_MV) ? 200 : 1000;
		on     = (mv < VOLTAGE_CRIT_MV) ? 100 : 120;

		if(now - beep_tick >= period) beep_tick = now;

		phase  = now - beep_tick;
		Buzzer = (phase < on) ? 1 : 0;
#else
		/* Keep PA8 low at every sample, including critical voltage. */
		Buzzer = 0;
#endif
	}
}
