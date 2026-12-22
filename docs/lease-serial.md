# 通过 TRES 租约控制 DeskSerialHub 串口

TRES 1.2.28 和 DeskSerialHub 1.2.44 提供这套工具。标准版和 RSB 版的本机共享端口均可用。外部 TCP-COM、仅透明转发的集群端口、未启用共享或未注册控制入口的端口仍按原来的 TCP 规则使用。

## Agent 调用示例

1. 调用 `res_apply`，取得 `lease.lease_id`。从 `serial_channels` 选择 `capabilities.provider == "deskserialhub"` 的通道，检查 `capabilities.tools` 和 `capabilities.modem.protocols`。排队时等 `res_ticket` 返回已授予的租约。也可以通过设备详情刷新串口列表。
2. 所有新工具都带相同的三个定位参数，分别取租约 ID、通道的 `source.node_id`、`source.slot`。同一设备在不同节点可能有相同槽号，未传节点且结果不唯一时拒绝操作。
3. 调用 `res_serial_status` 检查实时状态。若其他程序正占用该口，先协调释放。打开和传输均会占用此口，切回透明 TCP 前先关闭。
4. 如需高速传输，由 Agent 通过 ADB Shell、板卡命令或已有工具设置设备侧速率，再调用 `res_serial_set_params`。设备已就绪时可以直接传输，不要求协商或改速。
5. 传输完成后检查结果。可按原速率继续传输，也可分别恢复设备端和本地参数。释放设备前确认目标设备仍能正常通信。

例如以下是一次临时改速的 MCP 参数，波特率填在 params 内。

```json
{"lease_id":"L-example","node_id":"node-example","slot":1,"params":{"baud":921600}}
```

按相同的 lease_id、node_id 和 slot 调用 `res_serial_modem_send`。示例传输的文件内容为三个字节。

```json
{"lease_id":"L-example","node_id":"node-example","slot":1,"protocol":"ymodem","name":"test.bin","b64":"AQID"}
```

| 工具，均以 res_serial_ 开头 | 语义 |
|---|---|
| status / get_params | 查询实际状态和当前参数。关闭时参数为空 |
| open / close / reopen | 打开、关闭、重开。close、reopen 的 force=true 会断开其他连接，仅在确认可以中断后使用。重开使用端侧默认配置 |
| set_params / restore_params | 临时修改 baud、data_bits、stop_bits、parity、flow_control，或恢复第一次打开时的完整参数。不会写入设备画像 |
| write / flush | text、hex、base64 原始写入，每次至多 64 KiB。flush 默认排空发送队列，rx=true 丢弃输入缓冲 |
| modem_send / modem_recv | 按当前参数执行 xmodem、xmodem1k、ymodem 或 zmodem。单个文件上限 32 MiB。发送使用 b64，调用端还需考虑 MCP 消息大小限制 |
| modem_status / modem_cancel | 使用返回的 job_id 查询或取消。完成后检查 running、ok、bytes、sha256、error |
| modem_download | 获取成功接收的文件，默认每次 48 KiB，最多 256 KiB。每块分别解码 b64，按 next_offset 续取到 eof 并核对 SHA-256 |

每个端口只保留本租约最近一次传输结果。启动下一个任务或释放前请先取走文件。传输期间强制关闭、切换参数和普通写入也会被拒绝，先取消任务。设备租约释放或到期时清理传输、本地参数和端口引用。断网时端侧按上次收到的租约剩余时间回收。恢复本地串口参数不代表板卡也已恢复。

## 注册与部署

- 本机共享端口经 `POST /api/comres/register` 的 `caps.serial_control` 声明，包含版本、协议、大小上限及每个 COM 的端口标识与 TCP 地址。端口标识是端侧台账键，板卡身份仍用 fingerprint.identity.sn。心跳不发送该声明，新注册替换上一份清单。
- TRES 根据当前租约、凭据、绑定、节点授权和端口地址决定能否调用。Agent 只调用 TRES MCP，节点凭据由 TRES 保管。端侧再次检查实际 COM、台账键和监听端口。
- 管理 UI 仅绑定回环时，共享期间在通告网卡同一 HTTP 端口提供受节点令牌保护的 `POST /api/v1/lease-serial`。该入口不挂载管理页面、文档或其他 REST 路由。建议在受信网络内仅允许 TRES 访问。绑定失败不声明控制能力。
- 先准备好两个端侧升级包。TRES 1.2.28 保留 1.2.27 的最低端侧版本 1.2.43。安装 1.2.44 并重新共享后即可登记新能力。旧版 1.2.43 和被动 TCP 口不会获得新权限。两种资源可绑定在同一台设备上。

## QM10XD FrameX 异常恢复

1. 持有设备原租约时，优先用 `res_recover(level="readonly")` 诊断。能进入 Linux 时先评估恢复 adbd。确认系统损坏，再考虑 U-Boot 刷写。
2. 在 `res_apply`、`res_ticket` 或 `res_device_info` 的 `serial_channels[].recovery` 读取已匹配的配置。该字段仅提供候选流程，不证明当前已进入 U-Boot。被动 TCP 口不提供此流程。
3. 用 `res_firmware_versions(product_type="framex")` 查看品类配置的 Jenkins Daily Build。调用 `res_qm10xd_recovery(lease_id, slot, node_id, version="1072")`，核对实时端口、独立上下电能力、包名和 SHA-256。省略 version 时不访问固件源。此接口只读，验证原租约凭据。版本目录下有多个变体时明确选择，拒绝不匹配的板型、分区和启动参数。
4. 使用 [串口恢复工具](../qm10xd_uboot_ota_kit/README.md) 完成验证和受控写入。工具对接现有 TRES 的串口和电源接口，直接读取授权串口 TCP 输出。新接口上线前支持从 res_list_products 解析同主机的品类目录。无需在 DeskSerialHub 心跳增加字段。
5. 写入后核对 `res_device_reprobe`、`res_device_info` 和实际应用，记录版本后释放租约。U-Boot 损坏、无匹配包或无有效授权时停止。
