# QM10XD 租约内 TCP-COM 高速下载（研发联调版）

## 使用条件

先升级 TRES 服务，再升级 DeskSerialHub 和配套 registrar，重新注册后再替换 qmflash。旧版 Hub 不声明 qms2，中心会拒绝申请。旧版中心没有 res_serial_stream。旧式 TCP-COM 和 Modem 操作在无下载会话时保持原有行为。无需开放 Hub 本机管理端口。Windows 端侧打包按 quamm-res/docs/201-build.md 在 201 执行。此包只提供端侧源码补丁，尚未发布。

TRES 用 res_apply 申请普通设备，或用 res_debug_apply / res_debug_claim 获取调试租约。确认 serial_channels 中的串口属于目标板，工具包含 res_serial_stream。使用同一凭据，预留足够租期并由租用方维护心跳和续租。关闭同口终端和已打开的租约串口会话（res_serial_close），不要强制关闭他人的连接。确认板型、内存、镜像与分区兼容。

Windows 进程环境须预先配置 TRES_MCP_URL（本环境为 http://172.16.1.201:9100/mcp/）和 TRES_TOKEN（当前凭据，由本地凭据管理器注入）。不把令牌放进命令行、配置包或日志。从 WSL 启动 Windows EXE 时用 WSLENV 传递这两个变量。令牌只发送至配置的 MCP 地址，禁止自动重定向。TCP 数据通道和 HTTP 均无加密，只在可信隔离网络内使用。中心支持 HTTPS 地址。

## PowerShell 示例

在解压目录使用。示例地址是文档占位值。仅需提供目标 TCP 地址，无需指定 COM、节点、租约号、槽位、端侧令牌或波特率。

```powershell
$p = 'tcp://192.0.2.8:20021'
$m = '..\qm10xd_ota_kit\images\manifest.json'
.\qmflash.exe check $m --port $p --image 10
```

check 只做离线校验。首次实板先进入 UART BootROM 验证匹配的 PDL。下例仅向 RAM 发送 PDL 并执行，不发 NAND 写指令。准备好下载模式和电源，看到 waiting for ROM 再上电。工具不操作继电器。

```powershell
.\qmflash.exe pdl ..\qm10xd_ota_kit\images\bsp\pdl\u-boot-pdl-header.img --port $p --timeout 30 --capture 3
```

单独 PDL 测试只验证初始 115200 握手。加 --ram 同目录匹配的可执行 PERF 文件名可测试第二阶段高速下载。不要执行来源不明的 RAM 镜像。

确认授权及备份后，以下命令才用于写入。此处 10 是 LT00 包的 rootfs，其他工程按 manifest 指定。TCP 下载必须显式选择镜像，可重复 --image。

```powershell
.\qmflash.exe download $m --port $p --image 10
```

默认 115200 8N1 起步，目标回应协议变速命令后切至 1500000。手动指定 --baud 115200 可全程低速，仍然使用租约。结束或异常断开时端侧尝试恢复原参数并关闭串口，整机租约留给申请者。完成后由申请者 res_release。中途断线需确认分区状态再重新进入 BootROM。没有自动断点续写。

## 调用和排查

- qmflash 向中心调用 res_serial_stream(endpoint)。中心按完整地址唯一匹配调用者的有效普通或调试租约，复核凭据、授权、端点、绑定、在线状态、USB SN 和节点能力。没有权限、地址不唯一或服务不支持时终止，不回退到普通 TCP。
- 中心通过已有认证的 POST /api/v1/lease-serial 下发 op=stream 和 lease_id、com、port_sn、tcp_port、ttl_s。Hub 独占会话，返回 protocol=qms2、host、port、greeting、ticket、ttl_s=15。票据一次有效。无连接时 15 秒清理。禁止记录票据。
- TCP-COM 仅标识租约资源。Hub 在同一上报网卡分配独立临时 TCP 端口，客户端核对地址并直连，认证完成即关闭临时监听，既有连接继续收发。工位防火墙需允许测试机直连该程序的动态端口。TRES 只负责授权和租约管理，数据与变速命令均经直连传输。客户端先验证服务端 QMS2 和 32 字节随机 greeting，再发 64 字节票据，收到 OK 才可收发。请求是单字节操作和大端 uint32 参数。W 追加指定长度数据，R 等待 0 至 200 ms，B 指定波特率并等待发送排空，C 关闭。应答为大端 uint32 长度和原始数据，每帧不超过 65536 字节。命令空闲 30 秒、租约过期或释放时关闭。串口队列溢出、映射变化、命令异常均停止传输。
- SERIAL_TARGET 检查当前租约和精确地址。SERIAL_UNSUPPORTED 检查端侧及重新注册。PORT_BUSY 检查占用和已打开的租约串口。握手失败先核对板卡、启动模式、供电、接线和初始速率。串口波特率是目标线速，实际吞吐需实测。

## 复测

包中 patches 分别在 quamm-res 与 vendor/deskserialhub 仓库执行 git apply --check 再 git apply。基线见 BASES.txt。QMProgNative 是独立 CLI 构建目录，WSL 安装 CMake、make 和 MinGW-w64 POSIX x86_64 后从解压根目录执行 bash QMProgNative/cli/dev/build-wsl.sh "$PWD"。

在 DeskSerialHub 源码目录使用有测试依赖的 Python 执行下列命令，KIT 为解压目录绝对路径。

```bash
PYTHONPATH=.:tests python "$KIT/QMProgNative/cli/dev/test-lease-wsl.py" "$KIT/qmflash.exe"
```

Windows EXE 经回环 TCP 对接实际 Hub 会话和调试保护代码，MCP HTTP 响应、UART 和 BootROM 由测试夹具模拟。断言原 TCP-COM 端口没有客户端连接，校验 PDL/RAM 原始字节、变速、恢复，以及 download 在 SDL 阶段主动撤销租约后的失败退出。日志里的 PORT_GONE 属于预期。中心鉴权与映射另用 tests/test_endpoint_contract.py 验证。未验证实体串口、QDP 全量写入、吞吐和冷启动。
