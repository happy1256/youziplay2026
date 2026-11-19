#include "system.h"

/*
 * C30D 128x64 OLED live page (5 Hz):
 *   - filtered battery voltage and low-voltage state
 *   - UART3 link state and face-target validity
 *   - C6 / PB14 PWM pulse widths, frequency and duty cycles
 *   - PWM-estimated and commanded angles (no physical angle feedback)
 */

#define DISPLAY_LINE_CHARS  16
volatile u32 g_oled_refresh_count=0;

/* Existing board font glyphs: Chinese "voltage too low" suffix (guo, di).
 * These legacy glyphs are stored bottom-to-top: byte 0 is the bottom
 * eight pixels of column 0, LSB first. Map source row 0 to display row 15
 * so Chinese and the top-to-bottom ASCII renderer share one orientation.
 */
static const u8 s_low_glyphs[2][32] = {
	{0x00,0x02,0x04,0xF8,0x04,0x02,0x02,0x82,0x02,0x12,0x0A,0xF2,0x02,0x02,0x02,0x00,
	 0x02,0x02,0x42,0x33,0x00,0x10,0x12,0x11,0x10,0x10,0x10,0xFF,0x10,0x10,0x10,0x00},
	{0x80,0x00,0x00,0xFF,0x00,0x00,0xFF,0x02,0x04,0x00,0x82,0x71,0x0C,0x02,0x1F,0x00,
	 0x00,0x01,0x06,0x1F,0xE0,0x00,0x3F,0x21,0x21,0x21,0x7F,0x41,0xC1,0x41,0x01,0x00}
};

static void Display_Low_Voltage(void)
{
	u8 glyph,col,row;
	for(glyph = 0;glyph < 2;glyph++)
	{
		for(col = 0;col < 16;col++)
		{
			for(row = 0;row < 16;row++)
			{
				OLED_DrawPoint((u8)(92 + glyph * 16 + col),(u8)(15 - row),
				    (s_low_glyphs[glyph][(row / 8) * 16 + col] >> (row % 8)) & 1);
			}
		}
	}
}

static void Display_Line(u8 y,const char *text)
{
	char line[DISPLAY_LINE_CHARS + 1];
	u8 i;

	for(i = 0;i < DISPLAY_LINE_CHARS;i++) line[i] = ' ';
	line[DISPLAY_LINE_CHARS] = '\0';

	if(text != NULL)
	{
		for(i = 0;(i < DISPLAY_LINE_CHARS) && (text[i] != '\0');i++)
		{
			line[i] = text[i];
		}
	}

	OLED_ShowString(0,y,(const u8 *)line);
}

/* Angles below are PWM estimates/commands, never measured shaft feedback. */
static u16 Display_Angle(s16 relative_cdeg)
{
    int value=(int)relative_cdeg+9000;
    if(value<0) value=0;
    if(value>18000) value=18000;
    return (u16)value;
}

static void Display_Render(void)
{
    char line[32]; /* Format complete values before the fixed 16-character row. */
    u8 pwm14_state;
    GimbalObservation data;
    u16 mv,d6,db14,a6,ab14;
    u8 target_page=(u8)((getSysTickCnt()/3000U)&1U);
    Gimbal_Get_Observation(&data);
    mv=data.battery_mv;
    memset(OLED_GRAM,0,sizeof(OLED_GRAM));

    if(mv==0) Display_Line(0,"BAT:--.--V WAIT");
    else
    {
        snprintf(line,sizeof(line),"BAT:%02u.%02uV",
                 (unsigned int)(mv/1000),(unsigned int)((mv%1000)/10));
        Display_Line(0,line);
        if(g_low_voltage) Display_Low_Voltage();
        else OLED_ShowString(92,0,(const u8 *)"50Hz");
    }

    pwm14_state=Servo_PWM14_State();
    snprintf(line,sizeof(line),"U3:%s P14:%s",g_link_online ? "ON" : "--",
             pwm14_state==1 ? "OK" : (pwm14_state==2 ? "ERR" : "WAIT"));
    Display_Line(16,line);

    snprintf(line,sizeof(line),"C6:%04u B14:%04u",
             (unsigned int)data.axis[0].pwm_us,(unsigned int)data.axis[1].pwm_us);
    Display_Line(28,line);
    d6=(u16)((u32)data.axis[0].pwm_us*10000U/SERVO_PWM_PERIOD_US);
    db14=(u16)((u32)data.axis[1].pwm_us*10000U/SERVO_PWM_PERIOD_US);
    snprintf(line,sizeof(line),"D:%02u.%02u/%02u.%02u%%",
             (unsigned int)(d6/100),(unsigned int)(d6%100),
             (unsigned int)(db14/100),(unsigned int)(db14%100));
    Display_Line(40,line);

    a6=Display_Angle(target_page ? data.axis[0].cmd_cdeg : data.axis[0].estimate_cdeg);
    ab14=Display_Angle(target_page ? data.axis[1].cmd_cdeg : data.axis[1].estimate_cdeg);
    snprintf(line,sizeof(line),"%s:%03u.%u/%03u.%u",target_page ? "CMD" : "EST",
             (unsigned int)(a6/100),(unsigned int)((a6%100)/10),
             (unsigned int)(ab14/100),(unsigned int)((ab14%100)/10));
    Display_Line(52,line);
    OLED_Refresh_Gram();
    g_oled_refresh_count++;
}

void Gimbal_Display_Init(void)
{
	char version[DISPLAY_LINE_CHARS + 1];
	g_oled_refresh_count=0;
	OLED_Init();
	memset(OLED_GRAM,0,sizeof(OLED_GRAM));
	snprintf(version,sizeof(version),"C30D FW%u.%u P%u",
	         (unsigned int)CAM_FW_VER_MAJOR,(unsigned int)CAM_FW_VER_MINOR,
	         (unsigned int)CAM_PROTO_VER);
	Display_Line(13,version);
	Display_Line(26,"UART3 C6/B14");
	Display_Line(39,"PWM OUTPUT ONLY");
	OLED_Refresh_Gram();
}

void Gimbal_Display_Task(void *pvParameters)
{
	u32 lastWakeTime = getSysTickCnt();

	(void)pvParameters;

	while(1)
	{
		Display_Render();
        vTaskDelayUntil(&lastWakeTime,F2T(RATE_5_HZ));
	}
}
