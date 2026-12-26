# PowerCom 对账与历史清理

## 兼容性与边界

仅更新中心 API 和 worker。无需 DDL、端侧升级或改变上报顺序。旧端可省略 register，按 true 处理。同步继续接受 devices[].id 或 power_dev、com、channels[].ch 或 channel、endpoint、register，以及增量 removed[] 中的 power_dev 和 channel。原有 revision、sync_epoch 防重放规则保持不变。

- full 的最终库存决定缺失项。delta 仅对 removed 明确指定的缺失项执行禁用，空增量也可识别历史改名。节点离线本身不会清空库存。明确 register=false 仍按原协议解注册并释放普通通道租约，调试组保留租约。单纯缺失不会强制释放。
- 同节点原键消失后才尝试迁移。使用标准化 TCP 端点，共享端点需按通道号唯一匹配。旧键仍在时按原键刷新。COM 可能复用，端点和名称同时变化时仅列出同 COM 同通道候选，需核对物理接线。端点复用也可能误判，改线须先解绑。
- 有效绑定要求 enabled 且库存键存在。bindings 的 stale 表示库存键缺失，独立于 enabled。inventory 仍保留已禁用行的绑定信息供恢复和排障。已禁用项不计数，申请租约时仍受 POWER_DISABLED 限制。重新上报同键或重新注册时尝试恢复，冲突时保留禁用并审计，排除冲突后可人工重新绑定。
- 同步只维护本节点绑定关联的投影。无绑定的 power 口没有可信节点归属，统一由管理员全局对账禁用。非 power 角色不会被覆盖。物理槽位被复用后，旧记录不能删除现有端口。若历史手工 power 口仍要使用，请在执行前核对并建立对应绑定。

## 运维步骤

下列接口均要求管理员登录。所有维护操作范围为全库，无法按节点限制。先备份数据库并核对所有节点的 details。预览不锁定快照，执行时会重新检查租约、库存和冲突。建议在低峰期操作。

1. GET /api/powerres/diagnostics 查看 orphan_bindings、orphan_ports、count_mismatches、conflicts、channels 及 counts。channels 提供物理、虚拟、禁用归属与不可用原因，不涵盖用户权限和完整调试池准入策略。worker 每小时只读检查，有异常时记录汇总。
2. POST /api/powerres/reconcile 先发送 `{"dry_run":true}`。核对 migrated、disabled、repaired 和 skipped 的明细。确认后发送 `{"dry_run":false}`。审计动作包括 powerres_migrate、powerres_disable_stale、powerres_repair_port。重复预览应无待写入项，跳过项需单独复核。
3. POST /api/powerres/prune-stale 先发送 `{"dry_run":true,"older_than_days":30}`。仅选择 updated_at 早于阈值、禁用、无库存且无有效租约的历史绑定。阈值接受 0 到 365000 的整数。审阅 deleted_port_id，确认无误后才可发送 `{"dry_run":false,"older_than_days":30,"confirm":true}`。先删除独占禁用端口的 SerialAction，再删端口和绑定，审计 powerres_prune_stale。刚禁用的记录保留至少 30 天（默认值）。无绑定端口不会被单独物理删除。
4. 两个 POST 默认 dry_run=true。接口写入失败时检查审计和日志，重新预览。物理删除只能从备份恢复，回退应用版本不能恢复数据。

## 201 DT45 演练

以 tests/test_powerres.py 的 DT45 快照为例，四路库存 power_com12，旧名 quam45-relay4-com9 的 CH1、CH2 分别对应 dev_5fe2152aa6 和 dev_d9e90f9e2b。若端点唯一且无租约或冲突，预计迁移 2、禁用 0、额外修复 0、默认清理 0。写入后 bound 为 2，CH3、CH4 无物理绑定。若同步已自动迁移，预览迁移为 0。先按 node_id 过滤返回明细，不能把全库总数当作 DT45 数字。
