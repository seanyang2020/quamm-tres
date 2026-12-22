/* QM10XD and QM10XV UART0, 24 MHz, 16550 register spacing 4.
 * U-Boot go <preload_base> <length hex> <divisor hex>. RAM only.
 * Preserve r9 (U-Boot gd), caller stack, clock mux and original divisor.
 */
typedef unsigned int u32;
typedef unsigned char u8;
#define UART ((volatile u32 *)0x08f00000)
#define DATA ((u8 *)0x40008000)
#define MAX_LEN 0xb00000
#define WAIT 3000000u
enum { DATA_REG=0, HIGH=1, LCR=3, LSR=5, USR=31 };
enum { SOH=1, STX=2, EOT=4, ACK=6, NAK=21, CAN=24 };

static int get(void)
{
    for (u32 i=0; i<WAIT; ++i)
        if (UART[LSR]&1) return UART[DATA_REG]&255;
    return -1;
}

static void put(u8 c)
{
    for (u32 i=0; i<WAIT; ++i)
        if (UART[LSR]&32) { UART[DATA_REG]=c; return; }
}

static int change(u32 from, u32 to)
{
    for (u32 i=0; i<WAIT; ++i) {
        if ((UART[LSR]&64)==0 || (UART[USR]&1)) continue;
        u32 lcr=UART[LCR];
        if (lcr!=EXPECTED_LCR) return -1;
        UART[LCR]=lcr|128;
        if (!(UART[LCR]&128)) return -1;
        int valid=UART[DATA_REG]==from && UART[HIGH]==0;
        if (valid) UART[DATA_REG]=to;
        UART[LCR]=lcr;
        return valid ? 0 : -1;
    }
    return -1;
}

static u32 number(const char *s)
{
    u32 x=0;
    while (*s) {
        unsigned c=*s++;
        if (x>0xffffff) return 0;
        if (c>='0' && c<='9') x=x*16+c-'0';
        else if (c>='a' && c<='f') x=x*16+c-'a'+10;
        else return 0;
    }
    return x;
}

#ifdef QM10XV
#include "watchdog.h"
#endif

/* XMODEM CRC16, SOH and STX. ACK duplicates without re-appending bytes. */
static int receive(u8 *out, u32 length, int guard)
{
    u8 seq=1, block[1024];
    u32 done=0, retries=0;
    int reply='C';
    while (retries++ < 48) {
        put(reply);
        int type=get();
        if (type==EOT && done==length) { put(ACK); return 0; }
        if (type==CAN || type==EOT) break;
        reply=done ? NAK : 'C';
        if (type!=SOH && type!=STX) continue;
        int id=get();
        int inv=get();
        u32 n=type==STX ? 1024 : 128;
        u32 crc=0;
        for (u32 i=0; i<n; i++) {
            int b=get();
            if (b<0) goto retry;
            block[i]=b;
            crc ^= (u32)b<<8;
            for (int bit=0; bit<8; bit++)
                crc=(crc<<1)^((crc&0x8000)?0x1021:0);
        }
        int hi=get();
        int lo=get();
        if (id<0 || (id^inv)!=255 || hi!=((crc>>8)&255) || lo!=(crc&255)) goto retry;
        if (done && id==(u8)(seq-1)) { reply=ACK; continue; }
        if (id!=seq || done>=length) break;
        for (u32 i=0; i<n && done<length; ++i) out[done++]=block[i];
#ifdef QM10XV
        if (guard) wdt_write(LOAD,TIMEOUT_TICKS);
#endif
        ++seq;
        retries=0;
        reply=ACK;
        continue;
retry:
        reply=NAK;
    }
    put(CAN); put(CAN);
    return 1;
}

#ifdef QM10XV
/* U-Boot enables I-cache but has no icache command. Keep this entry stub
 * invariant across revisions, including when replacing a staged binary. */
__attribute__((section(".entry"), naked))
int start(int argc, char **argv)
{
    __asm__ volatile("dsb sy\n"
                     "mov r2, #0\n"
                     "mcr p15, 0, r2, c7, c5, 0\n"
                     "dsb sy\n"
                     "isb sy\n"
                     "b run_preload");
}
int run_preload(int argc, char **argv)
#else
__attribute__((section(".entry")))
int start(int argc, char **argv)
#endif
{
    int guard=0;
#ifdef QM10XV
    struct guard saved;
    guard=argc==4 && number(argv[3])==1;
#endif
    if (argc!=3 && !guard) return 2;
    u32 n=number(argv[1]), div=number(argv[2]);
    if (!n || n>MAX_LEN || !(div==1 || div==2 || div==3 || div==5 || div==13)) return 3;
#ifdef QM10XV
    if (guard && wdt_begin(&saved)) return 6;
#endif
    int rc=4;
    if (!change(13,div)) {
        rc=receive(DATA,n,guard);
        if (change(div,13)) rc=5;
    }
#ifdef QM10XV
    if (guard) {
        if (rc) wdt_expire();
        if (wdt_end(&saved)) return 7;
    }
#endif
    return rc;
}
