# QM10XD U-Boot 串口升级工具

已实测 FrameX、QM102D/LT00、64 MiB DDR、16 MiB SPI NOR、U-Boot 2017.09、UART0 115200 8N1。预加载程序只在 RAM 中运行，主机通过 U-Boot 命令完成校验、擦除和写入。其他 QM10XD 板型必须先核实 UART、时钟、内存和分区。U-Boot 本身损坏、进入不了命令行时，需要走厂商 ROM 下载流程。

## 使用条件

- Python 3.11 以上，仅使用标准库。运行主机需要能直连 TRES、DeskSerialHub 的租约串口 TCP 地址和所选 Daily Build 源。
- 默认使用 Codex 配置中的 `mcp_servers.quamm-tres.url` 和 `http_headers`。也可设置 `TRES_MCP_URL` 和 `TRES_TOKEN`，后者填申请设备的原始令牌。不要将凭据写入脚本、日志或固件包。
- 使用 TRES `res_apply` 申请目标设备。取得 `lease.lease_id`、`lease.device_id` 和目标 `serial_channels[]` 的 `source.node_id`、`source.slot`。确认品类、物理接线、独占权和供电。槽位不等于 Windows COM 号。停止其他串口会话并备份原有系统。健康系统断电前先同步文件系统。保持可靠供电，刷写无 A/B 原子回滚。
- 端侧需 DeskSerialHub 1.2.44 或具备相同控制能力的版本。被动 TCP 串口不可用。可用 `res_serial_status` 确认端口空闲，禁止强制抢占。用完调用 `res_release`。

## 选择镜像

在 SDK 根目录生成镜像，独占构建目录，避免 distclean 干扰其他进程。

```bash
make distclean && make framex && clog make xos -j32
export IMAGES="$PWD/out/qm10xd_linux/qmimages"
```

原版 SDK 如缺少 framex 目标，使用 `make project_framex_defconfig`。检查构建日志中的 `Built target base` 和镜像生成时间，clog 的返回码不能单独判定成功。进入本工具目录执行以下命令。

```bash
python3 ota.py --images "$IMAGES"
python3 ota.py --db 1072
python3 ota.py --db 1072 --package CURRENT-build_J1072_261219_qm.tar.gz
```

以上均为只读。DB 指品类登记的 Jenkins Daily Build 目录。列出候选后必须指定完整文件名，不能默认选择最大包。工具校验 SHA256SUMS，只在内存读取包内 qmimages 的指定普通文件。摘要用于检出传输损坏，使用受信任的构建源。

## 执行

在 Bash 中将变量设置为本次租约返回的值。设备已在 uboot# 命令行时省略 --cycle。该选项使用独享 PowerCom 通道断电再上电，以连续空格截停零秒自动启动。不要在正常运行的业务设备上尝试。

```bash
target=(--lease "$LEASE_ID" --node "$NODE_ID" --slot "$SLOT")
python3 ota.py "${target[@]}" --images "$IMAGES" --cycle --stage
python3 ota.py "${target[@]}" --images "$IMAGES" --flash-device "$DEVICE_ID" --restore-adb
```

第一条只验证 RAM，停留在 U-Boot。第二条重新传输并刷写，只有再次确认目标设备 ID 才执行。直接升级可以只执行第二条并按需增加 --cycle。改用 Jenkins 包时，将 --images 与目录替换成 --db 构建号 --package 完整文件名。--restore-adb 仅适用于已授权的调试机，确认 Linux 和 qxosui 正在运行后按需启动已有 adbd，并通过 TRES 复探。不更改开机启动策略。若复探失败，先检查串口、Wi-Fi 和 ADB，避免盲目重刷。

## 传输与恢复边界

1. 校验 manifest.json、script.ini、文件类型与长度、U-Boot 版本、RAM、启动参数和实际分区表。固件脚本只作为数据读取，禁止直接执行固件提供的命令。只处理 kernel-dtb、rootfs、logo。保留 SPL、U-Boot、ukey、misc、env、data 和 factory。启动参数不一致时停止，切换到匹配构建。
2. loadx 在 115200 下加载 qm10xd_uboot_preload.bin 到 0x41000000，校验后通过 go 执行。UART0 为 0x08f00000，24 MHz 时钟下按 16 倍采样分频。默认 1500000，每块结束双方恢复 115200。可指定 --baud 750000、500000、300000 或 115200。1.5 Mbaud 已实测，其他加速档需按转接器验证。
3. DeskSerialHub 使用 XMODEM-1K CRC16。每批最多 2 MiB，从高偏移开始，接收区 0x40008000。kernel-dtb 暂存于 0x40b10000，logo 暂存于 0x40e10000。全部 CRC32 通过后才写入，读回区 0x41100000。相同内容跳过擦写。失败后不自动复位，检查 U-Boot 提示符、控制台波特率和租约。擦写期间中断可能导致系统不可启动，使用保留的 U-Boot 和匹配镜像重新恢复。
4. 成功后核对 ADB、固件指纹、应用进程及 TRES 探测等级。租约和 Agent 心跳由调用方管理。源码重建使用 `make -B CROSS_COMPILE=arm-linux-gnueabihf-`，离线自测使用 `python3 -m unittest -q test_kit`。

## 实测记录

172.16.60.198 通过 COM8、PowerCom、TRES 完成升级和再次断电验证。原版本 5cf9c90，新版本 7624faf。kernel-dtb、rootfs、logo 的 CRC32 分别为 f3edeb99、99888461、e6ed6153。U-Boot 分区内容未变。版本号相同的重新构建可能有不同摘要。Jenkins 1072 的 qm 与 huwen 包为 mem=32M，本次样机为 mem=35M，未将这两个包写入样机。
