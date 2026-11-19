#ifndef __TIMER_H
#define __TIMER_H

#include "sys.h"

/* 2-axis gimbal servo PWM output channels.
   PC6 -> TIM8_CH1 : pan(yaw)   PB14 -> TIM8_CH2N : tilt(pitch) */
#define SERVO_PAN_PORT   GPIOC
#define SERVO_PAN_PIN    GPIO_Pin_6
#define SERVO_PAN_SOURCE GPIO_PinSource6
#define SERVO_TILT_PORT   GPIOB
#define SERVO_TILT_PIN    GPIO_Pin_14
#define SERVO_TILT_SOURCE GPIO_PinSource14
#define Servo_PWM1      TIM8->CCR1
#define Servo_PWM2      TIM8->CCR2

/* Servo pulse width limits, unit: us (50Hz, CCR value = pulse width) */
#define SERVO_PWM_PERIOD_US 20000
#define SERVO_INIT      1500   /* center / zero point        */
#define SERVO_PWM_MIN   500    /* lower limit, protect servo */
#define SERVO_PWM_MAX   2500   /* upper limit                */

/* Both outputs share the same TIM8 clock and timebase. */
void TIM8_SERVO_Init(u16 arr,u16 psc);
void Servo_Output_Enable(u8 enabled);
u8 Servo_Output_Enabled(void);
/* MCU-side pin-level checks, not servo position/current/connection feedback. */
extern volatile u32 g_pwm14_high_good,g_pwm14_low_good,g_pwm14_bad_levels;
extern volatile u32 g_pwm14_coalesced;
/* Monotonic 50Hz period counter.  The gimbal microstep state machine uses
 * this hardware epoch instead of task delays, so one step is exactly one
 * physical PWM period even when the 100Hz control task is briefly late. */
extern volatile u32 g_servo_pwm_epoch;
u32 Servo_PWM_Epoch(void);
u8 Servo_PWM14_State(void); /* 0=waiting, 1=correct high/low samples, 2=fault/stale */
void TIM8_UP_TIM13_IRQHandler(void);
void TIM8_CC_IRQHandler(void);

#endif
