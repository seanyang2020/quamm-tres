/* Native register model. Build with cc -Wall -Werror test_watchdog.c. */
#include <assert.h>
typedef unsigned int u32;
static volatile u32 registers[9];
static int ticking;
static volatile u32 *sample(void)
{
    if (ticking && (registers[1]&2) && registers[7]) --registers[7];
    return registers;
}
#define WDT sample()
static volatile u32 gates=0x03addc05;
#define CLOCK_GATE gates
#define GATE_SET(bits) (gates|=(bits))
#define GATE_CLEAR(bits) (gates&=~(bits))
#define WAIT 100u
#include "watchdog.h"

int main(void)
{
    struct guard saved;
    registers[LOAD]=123;
    registers[CTRL]=MODE;
    assert(wdt_begin(&saved)!=0 && registers[LOAD]==123);
    registers[CTRL]=0;
    registers[RAW]=16;
    assert(wdt_begin(&saved)!=0);
    registers[RAW]=0;
    registers[COUNT]=50;
    assert(wdt_begin(&saved)!=0 && !registers[CTRL] && registers[LOAD]==123);
    ticking=1;
    assert(wdt_begin(&saved)==0 && registers[LOAD]==327680);
    assert(registers[CTRL]==MODE && !registers[LOCK]);
    assert(gates==0x03adde15);
    wdt_expire();
    assert(!registers[COUNT]);
    assert(wdt_end(&saved)==0 && !registers[CTRL] && registers[LOAD]==123);
    assert(gates==0x03addc05);
    return 0;
}
