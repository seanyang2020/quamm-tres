ENTRY(start)
SECTIONS {
    . = preload_base;
    .text : { KEEP(*(.entry)) *(.text*) *(.rodata*) }
    ASSERT(start == preload_base, "entry address mismatch")
    ASSERT(. < preload_base + 0x4000, "preload too large")
}
