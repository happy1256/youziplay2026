#include "usart.h"
#include "cam_comm.h"
#include <rt_sys.h>
#include <string.h>

/* Bare-metal startup must never issue BKPT 0xAB before main().
 * Retargeting only fputc is insufficient with the ARMCLANG standard library:
 * initio still opens stdin/stdout/stderr through _sys_open.
 */
#if defined(__ARMCC_VERSION) && (__ARMCC_VERSION >= 6010050)
__asm(".global __use_no_semihosting\n");
__asm(".global __ARM_use_no_argv\n");
#else
#pragma import(__use_no_semihosting)
#endif

const char __stdin_name[] = "STDIN";
const char __stdout_name[] = "STDOUT";
const char __stderr_name[] = "STDERR";

FILEHANDLE _sys_open(const char *name,int openmode)
{
    (void)openmode;
    if(strcmp(name,__stdin_name) == 0) return 0;
    if(strcmp(name,__stdout_name) == 0) return 1;
    if(strcmp(name,__stderr_name) == 0) return 2;
    return -1;
}

int _sys_close(FILEHANDLE handle)
{
    (void)handle;
    return 0;
}

int _sys_write(FILEHANDLE handle,const unsigned char *buf,unsigned len,int mode)
{
    unsigned i;
    (void)mode;
    if(handle != 1 && handle != 2) return (int)len;
    for(i = 0;i < len;i++) CamComm_Tx_Push_Byte(buf[i]);
    return 0;
}

int _sys_read(FILEHANDLE handle,unsigned char *buf,unsigned len,int mode)
{
    (void)handle;
    (void)buf;
    (void)mode;
    return (int)(len | 0x80000000u); /* No blocking console input: EOF. */
}

int _sys_istty(FILEHANDLE handle)
{
    return (handle >= 0 && handle <= 2) ? 1 : 0;
}

int _sys_seek(FILEHANDLE handle,long position)
{
    (void)handle;
    (void)position;
    return -1;
}

long _sys_flen(FILEHANDLE handle)
{
    (void)handle;
    return -1;
}

int _sys_ensure(FILEHANDLE handle)
{
    (void)handle;
    return 0;
}

char *_sys_command_string(char *cmd,int len)
{
    if(cmd != NULL && len > 0) cmd[0] = '\0';
    return cmd;
}

void _ttywrch(int ch)
{
    CamComm_Tx_Push_Byte((u8)ch);
}

void _sys_exit(int status)
{
    (void)status;
    while(1) { __asm volatile("wfi"); }
}

int fputc(int ch,FILE *stream)
{
    (void)stream;
    CamComm_Tx_Push_Byte((u8)ch);
    return ch;
}
