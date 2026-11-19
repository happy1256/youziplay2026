#include "usartx.h"
#include "system.h"
#include "cam_comm.h"

/*================= 串口错误快照, 方便调试时看 =================*/
volatile u8 g_last_uart_err = 0;      /* 最近一次 SR 错误标志(ORE/FE/NE/PE) */

#if USART3_USE_IDLE_DMA
static u8 usart3_dma_buf[USART3_DMA_BUF_SIZE];

/**************************************************************************
函数功能：USART3 接收 DMA 重新装载(普通模式, 每次IDLE后重启)
**************************************************************************/
static void usart3_dma_restart(void)
{
	DMA_Cmd(DMA1_Stream1,DISABLE);
	while(DMA_GetCmdStatus(DMA1_Stream1) != DISABLE);
	DMA_SetCurrDataCounter(DMA1_Stream1,USART3_DMA_BUF_SIZE);
	DMA_Cmd(DMA1_Stream1,ENABLE);
}

/**************************************************************************
函数功能：USART3 接收 DMA 配置
说    明：STM32F4 中 USART3_RX 固定为 DMA1_Stream1 / Channel4
**************************************************************************/
static void usart3_dma_config(void)
{
	DMA_InitTypeDef DMA_InitStructure;

	RCC_AHB1PeriphClockCmd(RCC_AHB1Periph_DMA1,ENABLE);

	DMA_DeInit(DMA1_Stream1);
	DMA_InitStructure.DMA_Channel            = DMA_Channel_4;
	DMA_InitStructure.DMA_PeripheralBaseAddr = (u32)&USART3->DR;
	DMA_InitStructure.DMA_Memory0BaseAddr    = (u32)usart3_dma_buf;
	DMA_InitStructure.DMA_DIR                = DMA_DIR_PeripheralToMemory;
	DMA_InitStructure.DMA_BufferSize         = USART3_DMA_BUF_SIZE;
	DMA_InitStructure.DMA_PeripheralInc      = DMA_PeripheralInc_Disable;
	DMA_InitStructure.DMA_MemoryInc          = DMA_MemoryInc_Enable;
	DMA_InitStructure.DMA_PeripheralDataSize = DMA_PeripheralDataSize_Byte;
	DMA_InitStructure.DMA_MemoryDataSize     = DMA_MemoryDataSize_Byte;
	DMA_InitStructure.DMA_Mode               = DMA_Mode_Normal;
	DMA_InitStructure.DMA_Priority           = DMA_Priority_Medium;
	DMA_InitStructure.DMA_FIFOMode           = DMA_FIFOMode_Disable;
	DMA_InitStructure.DMA_FIFOThreshold      = DMA_FIFOThreshold_HalfFull;
	DMA_InitStructure.DMA_MemoryBurst        = DMA_MemoryBurst_Single;
	DMA_InitStructure.DMA_PeripheralBurst    = DMA_PeripheralBurst_Single;
	DMA_Init(DMA1_Stream1,&DMA_InitStructure);

	USART_DMACmd(USART3,USART_DMAReq_Rx,ENABLE);
	DMA_Cmd(DMA1_Stream1,ENABLE);
}

/**************************************************************************
函数功能：IDLE 中断里把本次收到的数据交给协议解析, 然后重启DMA
**************************************************************************/
static void usart3_idle_handler(void)
{
	u16 len = USART3_DMA_BUF_SIZE - DMA_GetCurrDataCounter(DMA1_Stream1);
	u16 i;

	for(i = 0;i < len;i++) Gimbal_Parse_Byte(usart3_dma_buf[i]);

	usart3_dma_restart();
}
#endif /* USART3_USE_IDLE_DMA */

/**************************************************************************
函数功能：USART3 初始化, PD8=TX / PD9=RX
入口参数：bound 波特率
说    明：1) 打开 RXNE + ERR 中断, ORE/FE/NE/PE 都会被捕获
          2) 发送由 TXE 中断驱动, 平时 TXEIE 关闭
          3) 串口热插拔: 引脚配置成复用推挽 + 上拉, 上电时 TX 空闲为高,
             Type-C 先插后上电、先上电后插都不会让上位机卡在等待
**************************************************************************/
void uart3_init(u32 bound)
{
	GPIO_InitTypeDef GPIO_InitStructure;
	USART_InitTypeDef USART_InitStructure;
	NVIC_InitTypeDef NVIC_InitStructure;

	RCC_AHB1PeriphClockCmd(RCC_AHB1Periph_GPIOD,ENABLE);
	RCC_APB1PeriphClockCmd(RCC_APB1Periph_USART3,ENABLE);

	GPIO_PinAFConfig(GPIOD,GPIO_PinSource8,GPIO_AF_USART3);
	GPIO_PinAFConfig(GPIOD,GPIO_PinSource9,GPIO_AF_USART3);

	GPIO_InitStructure.GPIO_Pin   = GPIO_Pin_8|GPIO_Pin_9;
	GPIO_InitStructure.GPIO_Mode  = GPIO_Mode_AF;
	GPIO_InitStructure.GPIO_OType = GPIO_OType_PP;
	GPIO_InitStructure.GPIO_Speed = GPIO_Speed_50MHz;
	GPIO_InitStructure.GPIO_PuPd  = GPIO_PuPd_UP;
	GPIO_Init(GPIOD,&GPIO_InitStructure);

	/* NVIC: 抢占优先级 6, 数值必须大于 configLIBRARY_MAX_SYSCALL_INTERRUPT_PRIORITY(5) */
	NVIC_InitStructure.NVIC_IRQChannel                   = USART3_IRQn;
	NVIC_InitStructure.NVIC_IRQChannelPreemptionPriority = 6;
	NVIC_InitStructure.NVIC_IRQChannelSubPriority        = 0;
	NVIC_InitStructure.NVIC_IRQChannelCmd                = ENABLE;
	NVIC_Init(&NVIC_InitStructure);

	/* 8N1, 无硬件流控, 收发都开 */
	USART_InitStructure.USART_BaudRate            = bound;
	USART_InitStructure.USART_WordLength          = USART_WordLength_8b;
	USART_InitStructure.USART_StopBits            = USART_StopBits_1;
	USART_InitStructure.USART_Parity              = USART_Parity_No;
	USART_InitStructure.USART_HardwareFlowControl = USART_HardwareFlowControl_None;
	USART_InitStructure.USART_Mode                = USART_Mode_Rx | USART_Mode_Tx;
	USART_Init(USART3,&USART_InitStructure);

#if USART3_USE_IDLE_DMA
	usart3_dma_config();
	USART_ITConfig(USART3,USART_IT_IDLE,ENABLE);   /* IDLE 判定一帧结束 */
#else
	USART_ITConfig(USART3,USART_IT_RXNE,ENABLE);   /* 接收非空中断      */
	USART_ITConfig(USART3,USART_IT_ERR ,ENABLE);   /* 帧错/噪声/溢出    */
#endif

	USART_Cmd(USART3,ENABLE);

	/* 上行环形缓冲初始化, 之后 printf 才真正入队 */
	CamComm_Init();
}

/**************************************************************************
函数功能：USART3 中断: 收字节 + 清错误 + 发 TXE
说    明：1) 先读 SR, 再按需读 DR, 一次性把 ORE/FE/NE/PE 清掉,
             否则一次溢出就会永久丢字节
          2) FE/NE 的字节是坏的, 直接丢弃; ORE 的字节内容有效, 保留
          3) TXE 中断里只从 cam_comm 环形缓冲取字节写 DR
**************************************************************************/
void USART3_IRQHandler(void)
{
	u32 sr = USART3->SR;
	u32 err;
	u8  data = 0;
	u8  got  = 0;

#if USART3_USE_IDLE_DMA
	if((sr & USART_FLAG_IDLE) != 0)
	{
		volatile u32 tmp;
		tmp = USART3->SR;      /* 先读 SR */
		tmp = USART3->DR;      /* 再读 DR, 清 IDLE */
		(void)tmp;
		usart3_idle_handler();
	}
#else
	err = sr & (USART_FLAG_ORE | USART_FLAG_FE | USART_FLAG_NE | USART_FLAG_PE);

	if((sr & USART_FLAG_RXNE) != 0)
	{
		data = (u8)USART3->DR;          /* 读 DR: 同时清 RXNE 和 ORE */
		if((err & (USART_FLAG_FE | USART_FLAG_NE)) == 0) got = 1;
	}
	else if(err != 0)
	{
		(void)USART3->DR;               /* 仅错误: 读 DR 清除     */
	}

	if(err != 0)
	{
		g_last_uart_err = (u8)(err & 0xFF);
		CamComm_Count_Error(CAM_ERR_UART);
	}

	if(got) Gimbal_Parse_Byte(data);
#endif

	/* TXE: 只有 TXE 真正置位且 TXEIE 使能时才写 DR,
	   否则(比如本次是 RXNE 中断)写 DR 会把正在发送的字节冲掉 */
	if(((USART3->SR & USART_FLAG_TXE) != 0) &&
	   ((USART3->CR1 & USART_CR1_TXEIE) != 0))
	{
		s16 b = CamComm_Tx_Pop();

		if(b >= 0)
		{
			USART3->DR = (u8)b;
		}
		else
		{
			USART3->CR1 &= ~USART_CR1_TXEIE;
		}
	}
}

/**************************************************************************
函数功能：非阻塞发送一个字节(只入队)
说    明：名字保持不变以兼容旧调用, 语义已改为入队, 绝不阻塞
**************************************************************************/
void usart3_send(u8 data)
{
	CamComm_Tx_Push_Byte(data);
}

/**************************************************************************
函数功能：非阻塞发送一串数据(只入队)
**************************************************************************/
void usart3_send_buf(const u8 *buf,u16 len)
{
	u16 i;

	for(i = 0;i < len;i++) CamComm_Tx_Push_Byte(buf[i]);
}

/**************************************************************************
函数功能：阻塞发送, 只允许在上电初始化阶段使用(任务里禁止调用)
说明    ：调试串口线接反/无上位机时会卡住, 所以设了超时
**************************************************************************/
void usart3_send_blocking(const u8 *buf,u16 len)
{
	u16 i;
	u32 timeout;

	for(i = 0;i < len;i++)
	{
		timeout = 100000;
		while(((USART3->SR & USART_FLAG_TXE) == 0) && (--timeout != 0));
		if(timeout == 0) return;
		USART3->DR = buf[i];
	}
}
