# QMFlash 0.3.0-beta.1 · TRES 远程串口下载

供授权的内部开发和联调使用。此包不带固件、Token 或工位配置。Windows 端无需安装 Python，无需 Qt。WSL 端使用包中的 qmflash 启动脚本。TCP-COM 是资源标识，烧录数据使用 QMS2 独立通道。

## 准备工作

1. 管理员先部署支持 res_serial_stream 的 TRES，再部署相应通道的 DeskSerialHub 1.2.60（main 或 feat），重新注册串口。工位防火墙须允许测试主机访问该进程的临时端口。使用可信隔离网络，优先使用 HTTPS 中心。QMS2 数据通道未加密。
2. 在 TRES 申请或认领设备，确认租约仍有效、板型和镜像匹配。使用申请租约的同一凭据。关闭占用对应串口的终端及已打开的租约串口会话，预留足够时间烧录。
3. 核对镜像 ID 和分区。完整下载会覆盖清单内所有镜像，可能清空 data 和 usrdata。提前备份，取得相应写入授权。check 只校验文件和清单，不核对实际板型。

## 人工操作

双击 qmflash-pc.cmd。已有 Codex 配置时回车自动选择。首次手动配置选 1，输入可信的 TRES MCP 完整 URL 和 Token。Token 隐藏输入，保存至当前 Windows 用户的凭据管理器 Quamm/TRES/default。再次配置会替换原值。选 2 使用手工凭据，选 3 清除手工凭据。此操作不修改 Codex 配置。

通过连接检查后，粘贴 TCP-COM 地址，选择 manifest.json。输入逗号分隔的镜像 ID 或 ALL，核对清单后输入 FLASH 进行写入。请按板型进入 BootROM 模式，看到等待握手再上电。Windows 若限制 PowerShell 脚本，可在终端使用下方命令。请遵守本机脚本策略。

手动命令示例，示例中心和资源地址均需替换。首次配置时直接粘贴令牌内容，不含 Bearer 前缀。

```powershell
.\qmflash.exe auth set https://tres.example.org/mcp/
.\qmflash.exe auth status --auth saved
.\qmflash.exe auth probe --auth saved
.\qmflash.exe check .\qmimages\manifest.json --image 5
.\qmflash.exe download .\qmimages\manifest.json --port tcp://192.0.2.8:9260 --auth saved --image 5
```

## AI 与自动化

Windows 执行 qmflash.exe。WSL 执行 ./qmflash，必要时先 chmod +x qmflash。WSL 脚本会转换固件路径并传递当前用户的 Codex 配置目录。直接运行 Windows EXE 默认读取 Windows 用户目录。检查和探测均不打开串口。

```bash
./qmflash --version
./qmflash auth status
./qmflash auth probe
./qmflash check ./qmimages/manifest.json
# 仅在已获全量覆盖授权时执行
./qmflash download ./qmimages/manifest.json --port tcp://192.0.2.8:9260
```

只更新部分分区时追加 --image ID，可重复。CLI 的 download 不询问确认。未指定 --image 时全量写入。普通 COM 口和离线 check 无需 TRES。下载工具不控制供电，不自动续租。调用者负责心跳、续租、验证和释放租约。串口初始为 115200，默认协商至 1500000，指定 --baud 115200 可全程低速。中断后需确认分区状态再重新进入 BootROM。

### 凭据与返回值

- auto 按顺序查找完整的 TRES_MCP_URL 与 TRES_TOKEN 环境变量对、Codex quamm-tres 配置、Windows 手工凭据。可用 --auth mcp、--auth saved、--auth env 强制选择。已选配置无效或服务拒绝后不会尝试其他身份。
- Codex 读取 CODEX_HOME/config.toml 或当前用户 .codex/config.toml 的 mcp_servers.quamm-tres。支持 HTTP URL 配合 http_headers.Authorization 的 Bearer 值、bearer_token_env_var 或 env_http_headers.Authorization 三选一。WSL 自定义环境变量转发需要 Python 3.11 及以上。未实现其他客户端的配置格式、stdio 和 OAuth。
- auth status 输出本地凭据来源和中心地址。auth probe 只读调用 res_my_leases 与 tools/list，返回 JSON。authenticated=true 且 res_serial_stream=true 才能继续。它不验证具体串口的空闲状态或工位版本。
- 无人值守优先复用 MCP 配置。受控部署可以从秘密管理工具通过标准输入执行 auth set MCP_URL --token-stdin，命令会持久保存令牌。禁止把令牌放在命令行、固件目录、共享包或日志里。auth clear 删除手工保存的凭据。
- 返回 0 表示成功，其他值表示失败。1 常见于参数或配置错误，4 常见于接口不支持、设备不可达或租约不匹配。探测无接口请升级中心。连接失败请核对身份、租约、端侧注册、串口占用和防火墙。

## 调用和排查

- qmflash 向中心调用 res_serial_stream(endpoint)。中心按完整地址唯一匹配调用者的有效普通或调试租约，复核凭据、授权、端点、绑定、在线状态、USB SN 和节点能力。没有权限、地址不唯一或服务不支持时终止，不回退到普通 TCP。
- 中心通过已有认证的 POST /api/v1/lease-serial 下发 op=stream 和 lease_id、com、port_sn、tcp_port、ttl_s。Hub 独占会话，返回 protocol=qms2、host、port、greeting、ticket、ttl_s=15。票据一次有效。无连接时 15 秒清理。禁止记录票据。
- TCP-COM 仅标识租约资源。Hub 在同一上报网卡分配独立临时 TCP 端口，客户端核对地址并直连，认证完成即关闭临时监听，既有连接继续收发。工位防火墙需允许测试机直连该程序的动态端口。TRES 只负责授权和租约管理，数据与变速命令均经直连传输。客户端先验证服务端 QMS2 和 32 字节随机 greeting，再发 64 字节票据，收到 OK 才可收发。请求是单字节操作和大端 uint32 参数。W 追加指定长度数据，R 等待 0 至 200 ms，B 指定波特率并等待发送排空，C 关闭。应答为大端 uint32 长度和原始数据，每帧不超过 65536 字节。命令空闲 30 秒、租约过期或释放时关闭。串口队列溢出、映射变化、命令异常均停止传输。
- SERIAL_TARGET 检查当前租约和精确地址。SERIAL_UNSUPPORTED 检查端侧及重新注册。PORT_BUSY 检查占用和已打开的租约串口。握手失败先核对板卡、启动模式、供电、接线和初始速率。串口波特率是目标线速，实际吞吐需实测。

## 双分支验收

main 使用 TRESEndPoint.exe，feat/rsb-bridge-0440 使用 MCPEndPoint.exe。保留两边独立的注册和 RSB 行为。分别进行全量 pytest、与中心的 tests/test_endpoint_contract.py、独立 Windows 打包和健康检查。旧端不声明 qms2，新中心拒绝申请；旧中心缺少 res_serial_stream。保留原 TCP-COM 及 Modem 使用方式。

回环验证使用 Windows CLI、测试中心和真实 Hub 会话代码，模拟串口与 BootROM。检查原 TCP-COM 无连接、独立连接收发、波特率切换与恢复、租约撤销后立即退出。实板验收需补充跨机器的完整下载、断电重启和吞吐记录，区分 RPC 兼容测试与 QMS2。
