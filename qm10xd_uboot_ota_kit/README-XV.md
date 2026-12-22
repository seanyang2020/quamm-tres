# QM10XV U-Boot 串口恢复

宝威样机已验证三档 RAM 变频传输，看门狗异常复位与完整刷写尚未验证通过。支持 64 MiB DDR、QM102V、U-Boot 2017.09、UART0 115200 8N2。板上必须仍能进入 uboot#，需具备 loadx、go、crc32、mw、cp、md、bdinfo 和对应的闪存命令。工具不会修复引导器，也没有断电回滚能力。

| TRES 品类 | 设备指纹 | 镜像清单包名 | 允许写入 |
|---|---|---|---|
| study_lv | project_study_lv_debug_defconfig | studypilot | NAND system、rootfs、boot |
| study_lv | project_study_baowei_debug_defconfig | studypilot | NAND system、rootfs、boot |
| qm10xv_full | project_qm10xv_full_defconfig | qm10xv_full | NOR rootfs、kernel |

同名固件包不一定适配同一块板。使用指定工程或其已确认的 Jenkins 任务。工具从 rootfs.ubi 内的 config.gz 头读取工程名，并与 TRES 设备指纹核对。宝威与普通 study_lv 不可互刷。Jenkins J201 实际为宝威工程。脚本只用来核对镜像，不执行其中的命令。保留 Flash.img 所含的引导区、环境、misc、恢复分区、用户数据和缓存。遇到布局、启动参数、内核读取长度不符或升级范围内存在坏块时停止。

## 离线预检

使用 Python 3.11 或更新版本，无第三方依赖。源码构建示例如下，确保 SDK 是独占工作副本。

```bash
make distclean && make project_study_baowei_debug_defconfig && clog make xos -j32
python3 "$KIT/xv.py" --model study_lv --images out/qm10xv_linux/qmimages
```

## 日构建和租约

通过 res_apply 申请带 DeskSerialHub 共享串口的设备。调用 res_qm10xv_recovery 核对 lease_id、slot、node_id 和可选的 Jenkins 构建号。从同一个 TRES 服务用 Bearer 令牌访问 kit.download_path，核对 kit.sha256 后解压。不要向 DB 源转发令牌。工具默认读取 Codex 的 quamm-tres 配置，也可使用 TRES_MCP_URL 和 TRES_TOKEN。缺少 SHA256SUMS 时，用可信构建渠道提供的摘要作为 --sha256。只列包或解析镜像不会操作设备。

```bash
python3 xv.py --model study_lv --db 201
python3 xv.py --model study_lv --db 201 --package "$FILE" --sha256 "$DIGEST"
```

## 真机验证

先备份，确认物理接线、独占租约和可靠供电。保持租约心跳。手动进入 U-Boot 后运行下列命令。带独立 PowerCom 时，可给第一条命令增加 --cycle 自动断电重启并中断引导。被动 TCP-COM 不支持本流程。

```bash
target=(--model study_lv --images "$IMAGES" --lease "$LEASE" --slot "$SLOT" --node "$NODE")
python3 xv.py "${target[@]}" --stage --baud 115200
python3 xv.py "${target[@]}" --stage --baud 1500000
# 仅在获得写入授权且目标 ID 核对无误后运行
python3 xv.py "${target[@]}" --flash-device "$DEVICE_ID" --baud 1500000
```

loadx 在 115200 下加载 qm10xv_uboot_preload.bin 到 0x42b00000。go 启动 RAM 接收程序，分块使用 XMODEM-1K，每次传输后恢复 115200。全部 RAM CRC 匹配后才允许擦写。写完每个分区按 1 MiB 回读校验，最后复位。低日志级别可能无法自动识别 Linux 启动，超时先核对 ADB、固件指纹和应用状态，不要直接重刷。操作完成后用 res_release 释放设备。

## 长供电样机的看门狗

仅 study_lv 可显式附加 `--watchdog`。首次实测用 `--stage --watchdog`，保持串口日志和人工复位手段。依据 QM102V 规格书第 4.9 节和 SDK 的 mol_wdt.c，使用 32768 Hz 的硬件计数器，窗口为 10 秒。临时按宝威内核的时钟设置启用 WDT 和 APB 两路时钟，结束后恢复。已有看门狗在运行、中断已使能、寄存器读回异常或计数器不递减时拒绝接管。未验证实体板上的复位路径。

仅在每次 go 启动 RAM 收包后临时启用。只有校验通过、序号正确的新数据块续期，重复包不续期。接收中断后等待硬件复位，避免直接返回持续喂狗的 U-Boot 命令行。正常结束恢复原配置，写入前再次检查。初始 loadx、分块间的命令行等待、擦写、回读和 Linux 启动不受该选项保护。长供电板需手动进入 U-Boot 或从已授权的正常系统触发重启，不使用 --cycle。擦写中断后需要重新进入 U-Boot 恢复，不能依靠看门狗回滚。

在具备人工断电条件时，使用 `python3 xv.py "${target[@]}" --stage --watchdog --test-watchdog` 单独验证异常复位。该模式仅装载 RAM 接收程序并故意不给数据，不会擦写或主动发送 reset。观察 10 秒左右是否重新出现启动日志，核对 ADB、Linux boot_id 和应用进程。若测试失败，停止升级并排查，必要时人工断电恢复。
