# 虚拟设备绑定与复用

TRES 1.2.54 管理资源绑定，DeskSerialHub main 与 RSB 1.2.64 显示创建候选和已绑定资源。先升级 TRES。旧端仍可读取 `resources`，服务端会拒绝重复创建。新端连接旧 TRES 时回退到旧目录，旧服务端没有全局唯一性保障。注册、心跳和串口控制协议不变。

## Agent 操作

1. 先调用 `res_debug_resources`。在 `devices` 中选中自己的空闲设备，检查 `can_apply`、串口和电源接线，再调用 `res_apply(device_id="DBG-…")`。私有设备请向所有者获取一次性认领码，调用 `res_debug_claim`。仅凭设备 ID 不能跨账号申请。
2. 只有 `available_resources` 可以组合创建。旧字段 `resources` 返回同一候选列表。`bound_resources` 列出已绑定通道、状态、接线变化和可用操作。只向有权限的用户展示对应设备信息。
3. `res_debug_apply` 收到本人完整匹配的空闲组合会复用原 ID、名称及通道角色，新的用途记在本次租约。部分重叠、涉及多台设备或跨账号时会返回 `RESOURCE_ALREADY_BOUND`。请重新查目录，不要拆分请求或强制关闭串口。QMFlash 的短期授权只能直接申请单串口组合。
   完整凭据调用 `res_serial_targets`（`include_catalog` 为 true 或 false）时，本人空闲且可申请的多资源已绑定串口出现在 `ports`：`state=available`，`device_id` 为 `DBG-…`，`recommended_action` 为 `{"tool":"res_apply","device_id":"DBG-…"}`。同组 PowerCom 以 `power_channels` 列出 `resource_id`、`node_id`、`power_dev`、`channel`、`role`、`label`，用途取自保存配置，没有电源通道时省略该数组。随后只用 `res_apply(device_id, agent_info)` 整组复用，取得租约后再 `res_serial_stream`。单串口已绑定设备、已持有租约和未绑定独立口保持原字段。扫码 `qmf_` 授权不列出多资源设备，也不得据此申请整组。
4. 接线变化时由所有者或管理员在空闲状态下编辑，核对通道用途后提交完整的 `resource_ids` 和 `confirm=true`。可按资源 ID 提交 `roles` 和 `labels`。最多两个节点、三路 PowerCom。端侧创建设备的资源必须属于原节点。移除通道不会删除原租约历史。
5. `res_release` 释放租约。等待认领、已认领、空闲和释放中均保留绑定。新建未认领默认 30 分钟到期，成功认领后默认保留 72 小时。设备续期每次最多 7 天。租约与设备分别续期，在租时设备到期也不会中断当前租约。空闲删除或过期清理完成后才可重新组合。

## 运维核查

- 每个节点的串口及每个电源控制器通道各有唯一绑定。节点重报导致行号变化时，复用须核实串口身份。地址、接线或适配器变化时先检查实物，唯一适配器标识只用于发现冲突，不能据此自动授予控制权限。
- 迁移前备份并校验数据库，按节点、通道检查已有配置和租约。启动时按已有配置及活动租约回填 `debug_resource_binding`。一条记录的 `device_id` 与 `conflicts` 一同列出涉及的所有设备，排序首项不具有优先权。
- 发现历史重叠时显示 `CONFLICT`，保留全部原 ID、人工命名、所有者、租约和审计。已有租约可以心跳、续租、释放，冲突资源不能被重新申请。待接线和所有权核实后，由所有者或管理员删除空闲冗余配置或通过编辑移除冲突通道。也可等设备到期清理。只剩一个绑定时自动解除冲突。
- 已绑定资源仍可能因离线、实体设备人工绑定或端口变化而无法申请。保持原人工绑定，核查后再操作。不要通过解绑在租设备或修改历史记录消除提示。

## 管理员清理其他账号的配置

从 TRES 1.2.55 起，管理员可在设备中心删除其他账号的空闲虚拟设备。核对完整设备 ID、名称和通道后确认删除。接口 `POST /api/debug/device_delete` 跨账号操作必须显式传入 `confirm: true`。服务端在持锁状态下校验设备和租约，拒绝删除在租、等待认领或释放中的设备。删除只撤销指定配置的绑定，不发送断开串口或上下电指令。审计保留操作者、原所有者、名称、设备 ID、关联租约及通道清单。

## MCP 统一查询（TRES 1.2.60）

- `res_my_leases()` 查询当前账号的活跃租约。普通设备和虚拟设备分别返回 `device_type="physical"` 和 `"virtual"`。使用完整的 `device_id` 和 `lease_id` 调用后续工具。
- `res_list_devices()` 默认只列出可申请的设备。可传 `device_type="all" | "physical" | "virtual"`，默认 all。普通设备在前，两类合计不超过 limit。单独查虚拟设备可用 `res_list_devices(device_type="virtual", claimable_only=false)`，包括本人在租和本人未过期的空闲配置。空闲配置能否申请以 `claimable` 为准。
- `res_device_info(device_id=...)` 接受 dev_ 和 DBG-。私有虚拟设备对无权账号返回 NOT_FOUND。普通设备仅显示本人的租约详情。
- 三个接口共用 `display_name`、`name`、`model_class`、`status`、`state`、`granted_at`、`expires_at`、`ttl_minutes`、`remaining_seconds`、`agent_label`、`purpose`、`origin` 和 `device_expires_at`。时间按 UTC 解释。虚拟租约时长从认领或创建算到本次到期，向上取整到分钟。配置保留期单列在 device_expires_at。没有租约时租约时间为 null。
- 无 ADB 时 `adb_address=null`，无对应通道时 `serial_channels` 或 `power_channels` 为空数组。按 `source.node_id`、`source.slot` 定位串口，按节点、`power_dev` 和 `channel` 定位电源。保留虚拟设备的 `resource_id` 和通道备注。通道数 `channel_counts` 表示配置数量，实时可操作性仍由执行工具校验。
- 已有 `res_debug_resources`、申请、心跳、续租和释放接口均保持原有调用方式。查询不向端侧发送控制指令，不延长或释放租约。仅需升级中心端。
