/* QM102V spec 4.9 and SDK mol_wdt.c. Preserve clock gates and IRQ/reset routing.
 * Own the watchdog only during a RAM receive, never across flash commands. */
#ifndef WDT
#define WDT ((volatile u32 *)0x09600000)
#endif
enum { LOAD=0, CTRL=1, RAW=3, LOCK=6, COUNT=7, RUN=2, MODE=14 };
#define TIMEOUT_TICKS (10u * 32768u)

/* See qm102v/chip.c wdt_clk. U-Boot leaves both gates off on Baowei. */
#ifndef CLOCK_GATE
#define CLOCK_GATE (*(volatile u32 *)0x0c0000b0)
/* CONFIG_CLK_SAFE_GATE_OPS: write-one set/clear aliases. */
#define GATE_SET(bits) (*(volatile u32 *)0x0c0010b0=(bits))
#define GATE_CLEAR(bits) (*(volatile u32 *)0x0c0020b0=(bits))
#endif
#define WDT_GATES 0x210u
struct guard { u32 ctrl, load, clocks; };

static void restore_gates(const struct guard *g)
{
    GATE_CLEAR(WDT_GATES & ~g->clocks);
}

static void wdt_write(u32 reg, u32 value)
{
    WDT[LOCK]=0x1acce551;
    WDT[reg]=value;
    WDT[LOCK]=0;
}

static int wdt_sync(void)
{
    for (u32 i=0; i<WAIT; ++i)
        if (!(WDT[RAW]&16)) return 0;
    return -1;
}

static int wdt_end(const struct guard *g)
{
    wdt_write(CTRL,g->ctrl);
    if (wdt_sync() || WDT[CTRL]!=g->ctrl) return -1;
    wdt_write(LOAD,g->load);
    if (wdt_sync()) return -1;
    restore_gates(g);
    return 0;
}

static int wdt_begin(struct guard *g)
{
    g->clocks=CLOCK_GATE & WDT_GATES;
    GATE_SET(0x200u);
    GATE_SET(0x10u);
    if ((CLOCK_GATE & WDT_GATES)!=WDT_GATES) {
        restore_gates(g);
        return -1;
    }
    g->ctrl=WDT[CTRL];
    if ((g->ctrl & (RUN|1)) || wdt_sync()) {
        restore_gates(g);
        return -1;
    }
    g->load=WDT[LOAD];
    wdt_write(LOAD,TIMEOUT_TICKS);
    wdt_write(CTRL,MODE);
    wdt_write(LOAD,TIMEOUT_TICKS);
    if (!wdt_sync() && WDT[CTRL]==MODE) {
        u32 before=WDT[COUNT];
        for (u32 i=0; i<WAIT; ++i) {
            u32 now=WDT[COUNT];
            if (now && now<before && before<=TIMEOUT_TICKS) return 0;
            before=now;
        }
    }
    wdt_end(g);
    return -1;
}

/* Don't return to the U-Boot command loop on a lost transfer. It feeds
 * continuously. Bound this wait in case the counter or reset path fails. */
static void wdt_expire(void)
{
    u32 before=WDT[COUNT], stalled=0;
    while (before && before<=TIMEOUT_TICKS && stalled++<WAIT) {
        u32 now=WDT[COUNT];
        if (now<before) stalled=0;
        if (now>before) break;
        before=now;
    }
    for (u32 i=0; i<WAIT; ++i) (void)WDT[CTRL];
}
