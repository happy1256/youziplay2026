#include "timer.h"
#include "delay.h"

volatile u32 g_pwm14_high_good=0,g_pwm14_low_good=0,g_pwm14_bad_levels=0;
volatile u32 g_pwm14_coalesced=0;
volatile u32 g_servo_pwm_epoch=0;
static volatile u8 s_pwm14_levels=0;
static volatile u32 s_pwm14_last_irq_ms=0;
static volatile u8 s_servo_output_enabled=1;

/* Both monitored edges now belong to the same TIM8 counter as PC6. */
static void Servo_Pin_Monitor(void)
{
    u16 pending=(u16)(TIM8->SR & (TIM_IT_Update|TIM_IT_CC2));
    if(!pending) return;
    TIM_ClearITPendingBit(TIM8,pending);
    /* Count the update before handling a coalesced CC2 flag.  Returning first
     * would occasionally hide a complete 20ms period from the microstep
     * controller and stretch a pulse to two periods. */
    if(pending & TIM_IT_Update) g_servo_pwm_epoch++;
    if(pending==(TIM_IT_Update|TIM_IT_CC2))
    {
        g_pwm14_coalesced++;
        return;
    }
    s_pwm14_last_irq_ms=getSysTickCnt();
    if(pending & TIM_IT_Update)
    {
        if(SERVO_TILT_PORT->IDR & SERVO_TILT_PIN) {g_pwm14_high_good++;s_pwm14_levels|=1;}
        else {g_pwm14_bad_levels++;s_pwm14_levels&=(u8)~1U;}
    }
    if(pending & TIM_IT_CC2)
    {
        if(!(SERVO_TILT_PORT->IDR & SERVO_TILT_PIN)) {g_pwm14_low_good++;s_pwm14_levels|=2;}
        else {g_pwm14_bad_levels++;s_pwm14_levels&=(u8)~2U;}
    }
}

void TIM8_UP_TIM13_IRQHandler(void) { Servo_Pin_Monitor(); }
void TIM8_CC_IRQHandler(void) { Servo_Pin_Monitor(); }

u32 Servo_PWM_Epoch(void) { return g_servo_pwm_epoch; }

u8 Servo_PWM14_State(void)
{
    if(getSysTickCnt()-s_pwm14_last_irq_ms>100U) return 2;
    if(g_pwm14_high_good<2 && g_pwm14_low_good<2 && g_pwm14_bad_levels<4) return 0;
    return (s_pwm14_levels==3) ? 1 : 2;
}

/* Common GPIO configuration: both channels use TIM8 / AF3. */
static void Servo_Pin_Init(GPIO_TypeDef *port,u16 pin,u8 source)
{
    GPIO_InitTypeDef gpio;
    GPIO_StructInit(&gpio);
    gpio.GPIO_Pin=pin;
    gpio.GPIO_Mode=GPIO_Mode_AF;
    gpio.GPIO_Speed=GPIO_Speed_100MHz;
    gpio.GPIO_OType=GPIO_OType_PP;
    gpio.GPIO_PuPd=GPIO_PuPd_UP;
    GPIO_Init(port,&gpio);
    GPIO_PinAFConfig(port,source,GPIO_AF_TIM8);
}

u8 Servo_Output_Enabled(void) { return s_servo_output_enabled; }

void Servo_Output_Enable(u8 enabled)
{
    GPIO_InitTypeDef pin;
    if(enabled==s_servo_output_enabled) return;
    s_servo_output_enabled=enabled;
    if(!enabled)
    {
        TIM_CtrlPWMOutputs(TIM8,DISABLE);
        TIM_CCxCmd(TIM8,TIM_Channel_1,TIM_CCx_Disable);
        TIM_CCxNCmd(TIM8,TIM_Channel_2,TIM_CCxN_Disable);
        GPIO_ResetBits(SERVO_PAN_PORT,SERVO_PAN_PIN);
        GPIO_ResetBits(SERVO_TILT_PORT,SERVO_TILT_PIN);
        GPIO_StructInit(&pin);
        pin.GPIO_Mode=GPIO_Mode_OUT;pin.GPIO_OType=GPIO_OType_PP;
        pin.GPIO_PuPd=GPIO_PuPd_DOWN;
        pin.GPIO_Pin=SERVO_PAN_PIN;GPIO_Init(SERVO_PAN_PORT,&pin);
        pin.GPIO_Pin=SERVO_TILT_PIN;GPIO_Init(SERVO_TILT_PORT,&pin);
    }
    else
    {
        Servo_Pin_Init(SERVO_PAN_PORT,SERVO_PAN_PIN,SERVO_PAN_SOURCE);
        Servo_Pin_Init(SERVO_TILT_PORT,SERVO_TILT_PIN,SERVO_TILT_SOURCE);
        TIM_CCxCmd(TIM8,TIM_Channel_1,TIM_CCx_Enable);
        TIM_CCxNCmd(TIM8,TIM_Channel_2,TIM_CCxN_Enable);
        TIM_CtrlPWMOutputs(TIM8,ENABLE);
    }
}

/* PC6=CH1, PB14=CH2N. Use the same PWM1 reference and pulse conversion.
 * With CC2E=0 and CC2NE=1, RM0090 routes OC2REF to OC2N without inversion.
 * N polarity must stay HIGH: high for CCR2 us, low for the rest of 20ms.
 * CH2's primary pin PC7 remains disabled; PC8 is also retired.
 */
void TIM8_SERVO_Init(u16 arr,u16 psc)
{
    GPIO_InitTypeDef retired;
    TIM_TimeBaseInitTypeDef timebase;
    TIM_OCInitTypeDef output;
    TIM_BDTRInitTypeDef protection;
    NVIC_InitTypeDef interrupt;

    RCC_AHB1PeriphClockCmd(RCC_AHB1Periph_GPIOC|RCC_AHB1Periph_GPIOB,ENABLE);
    RCC_APB2PeriphClockCmd(RCC_APB2Periph_TIM8,ENABLE);
    TIM_Cmd(TIM8,DISABLE);
    TIM_CtrlPWMOutputs(TIM8,DISABLE);
    TIM_ITConfig(TIM8,TIM_IT_Update|TIM_IT_CC2,DISABLE);

    /* Retire v1.14's separate TIM12, including its shared break interrupt. */
    RCC_APB1PeriphClockCmd(RCC_APB1Periph_TIM12,ENABLE);
    TIM_Cmd(TIM12,DISABLE);
    TIM_ITConfig(TIM12,TIM_IT_Update|TIM_IT_CC1,DISABLE);
    interrupt.NVIC_IRQChannel=TIM8_BRK_TIM12_IRQn;
    interrupt.NVIC_IRQChannelPreemptionPriority=6;
    interrupt.NVIC_IRQChannelSubPriority=0;
    interrupt.NVIC_IRQChannelCmd=DISABLE;
    NVIC_Init(&interrupt);
    RCC_APB1PeriphClockCmd(RCC_APB1Periph_TIM12,DISABLE);

    TIM_CCxCmd(TIM8,TIM_Channel_3,TIM_CCx_Disable);
    GPIO_StructInit(&retired);
    retired.GPIO_Pin=GPIO_Pin_8;
    retired.GPIO_Mode=GPIO_Mode_IN;
    retired.GPIO_PuPd=GPIO_PuPd_NOPULL;
    GPIO_Init(GPIOC,&retired);
    Servo_Pin_Init(SERVO_PAN_PORT,SERVO_PAN_PIN,SERVO_PAN_SOURCE);
    Servo_Pin_Init(SERVO_TILT_PORT,SERVO_TILT_PIN,SERVO_TILT_SOURCE);

    /* One clock, one prescaler, one auto-reload, identical 50Hz periods. */
    TIM_TimeBaseStructInit(&timebase);
    timebase.TIM_Period=arr;
    timebase.TIM_Prescaler=psc;
    timebase.TIM_ClockDivision=TIM_CKD_DIV1;
    timebase.TIM_CounterMode=TIM_CounterMode_Up;
    timebase.TIM_RepetitionCounter=0;
    TIM_TimeBaseInit(TIM8,&timebase);
    TIM_ARRPreloadConfig(TIM8,ENABLE);

    TIM_OCStructInit(&output);
    output.TIM_OCMode=TIM_OCMode_PWM1;
    output.TIM_Pulse=SERVO_INIT;
    output.TIM_OCPolarity=TIM_OCPolarity_High;
    output.TIM_OCIdleState=TIM_OCIdleState_Reset;
    output.TIM_OutputState=TIM_OutputState_Enable;
    TIM_OC1Init(TIM8,&output);
    TIM_OC1PreloadConfig(TIM8,TIM_OCPreload_Enable);

    output.TIM_OutputState=TIM_OutputState_Disable;
    output.TIM_OutputNState=TIM_OutputNState_Enable;
    output.TIM_OCNPolarity=TIM_OCNPolarity_High;
    output.TIM_OCNIdleState=TIM_OCNIdleState_Reset;
    TIM_OC2Init(TIM8,&output);
    TIM_OC2PreloadConfig(TIM8,TIM_OCPreload_Enable);
    TIM_BDTRStructInit(&protection); /* no break, deadtime or automatic restart */
    TIM_BDTRConfig(TIM8,&protection);

    Servo_PWM1=SERVO_INIT;
    Servo_PWM2=SERVO_INIT;
    g_pwm14_high_good=g_pwm14_low_good=g_pwm14_bad_levels=g_pwm14_coalesced=0;
    g_servo_pwm_epoch=0;
    s_pwm14_levels=0;s_pwm14_last_irq_ms=getSysTickCnt();
    TIM_SetCounter(TIM8,0);
    TIM_GenerateEvent(TIM8,TIM_EventSource_Update);
    TIM_ClearITPendingBit(TIM8,TIM_IT_Update|TIM_IT_CC2);

    interrupt.NVIC_IRQChannelCmd=ENABLE;
    interrupt.NVIC_IRQChannel=TIM8_UP_TIM13_IRQn;
    NVIC_Init(&interrupt);
    interrupt.NVIC_IRQChannel=TIM8_CC_IRQn;
    NVIC_Init(&interrupt);
    TIM_ITConfig(TIM8,TIM_IT_Update|TIM_IT_CC2,ENABLE);
    TIM_CtrlPWMOutputs(TIM8,ENABLE);
    TIM_Cmd(TIM8,ENABLE);
}
