# tres-1.2.2 —— node-res 暴露绑定设备与 owner — 停住等审

> task_id: `tres-1.2.2`
> 范围：仅 node-res 读视图补 bound/owner 字段 + 单测 + VERSION 1.2.2；不 push / 不部署 / 不动 DB

## 完成项

1. `_tcp_com_item` 无条件返回 `bound_*` + owner/ACL；旧 `device_id`/`display_name` 语义不变。
2. `_powercom_item` / idle 经 `PowerResBinding` 补 `bound_device_id`/`bound_display_name`/`device_owner`。
3. 批量 Device + PowerResBinding，避免 N+1。
4. 新增 3 条单测；全量 pytest `677 passed`。
5. 提交：`feat(node-res): 暴露绑定设备与 owner 信息 + 1.2.2`。

## 等审

- 请审证据四要素；勿自动部署 / push。
