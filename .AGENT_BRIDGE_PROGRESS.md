# tres-1.2.1 —— 心跳/续约一致性修复 — 停住等审

> task_id: `tres-1.2.1`
> 范围：TRES 侧 renew 视同心跳、心跳块字段对齐、设置页只读提示、VERSION 1.2.1；不 push / 不部署

## 完成项

1. `renew()` 刷新 `last_heartbeat_at`（审计仍记 `renew`）；`heartbeat()` 返回补 `ttl_minutes`/`next_heartbeat_by`。
2. `res_apply` / `res_health` 心跳块补齐 tool/how_to/effective_deadline_rule/ttl_minutes；MCP docstring 同步。
3. 设置页：TTL > interval+grace 时只读提示提前回收；保存逻辑未改。
4. 新增 `tests/test_lease_heartbeat.py`（4）；全量 pytest `674 passed`；`npm run build` 绿。
5. 提交：`fix(lease): 心跳/续约一致性修复 + 1.2.1`。

## 等审

- 请审证据四要素；勿自动部署 / push。
