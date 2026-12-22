CROSS_COMPILE ?= arm-linux-gnueabihf-
all: qm10xd_uboot_preload.bin qm10xv_uboot_preload.bin
qm10xd_uboot_preload.bin: CONFIG = -DEXPECTED_LCR=3 -Wl,--defsym,preload_base=0x41000000
qm10xv_uboot_preload.bin: CONFIG = -DQM10XV -DEXPECTED_LCR=7 -Wl,--defsym,preload_base=0x42b00000
qm10xd_uboot_preload.bin qm10xv_uboot_preload.bin: preload.c preload.ld watchdog.h Makefile
	$(CROSS_COMPILE)gcc $(CONFIG) -march=armv7-a -marm -mfloat-abi=soft -ffixed-r9 -Os -Wall -Werror -ffreestanding -fno-stack-protector -fno-pic -nostdlib -static -Wl,--build-id=none,-T,preload.ld -o $@.elf preload.c
	$(CROSS_COMPILE)objcopy -O binary $@.elf $@
	rm $@.elf
