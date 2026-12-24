DeskSerialHub 本机诊断（QUAMING-23 / QUAMING-53）

1. 解压到普通目录，保持 DeskSerialHub 正常运行，双击 Collect.cmd。
2. 桌面会生成 DSH-机器名-时间.json。请用记事本检查，再作为附件添加到工单。
3. 如自定义 HTTP 端口，在此目录用 PowerShell 运行 .\Collect.ps1 -Port 端口号。
4. 如果 Windows 策略阻止脚本，请联系本机管理员。无需修改执行策略或防火墙。

只读本机 127.0.0.1 的 health 和 ports 接口，按事件类型汇总最近日志中的 COM4、COM5 信息。
文件包含 Windows 机器名、时间、版本、端口号及状态，不包含原始串口内容、令牌、完整指纹或原始日志。
不连接串口，不改勾选、绑定或租约，不启动、停止或更新程序，不上传数据。
snapshot_error 表示状态接口不可用，报告可能仅含日志摘要。此工具不能代替真机探测或远程安装。
