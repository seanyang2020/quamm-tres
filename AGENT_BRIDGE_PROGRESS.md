# t1282 放开 usr 手动探测 + 探测失败原因（0.54.28）— 停住等审

> task_id: `t1282`  
> 状态：**实现完成 + 单测/全量验证通过**；已本地 commit；未 push / tag / 部署 201  
> VERSION：`0.54.28`

## 做了什么

1. **需求 A**：`device_probe_registered` 去掉注册人归属校验；任意登录用户可探非 retired；批量探测仍 admin。前端 `canProbeDevice` 与 `canEditDevice` 解耦。
2. **需求 B**：`prober_real` 失败原因进 `ProbeResult.error`；`device.last_probe_error` + 幂等迁移；API/列表/capabilities 可见；Web ElMessage/详情/能力卡展示。
3. 单测 `tests/test_manual_probe_acl_and_error.py`；全量 477 passed / 7 failed（基线失败未增）。

## 未做 / 待审

- 未 push / tag / 部署 172.16.1.201
- 等审通过后再决定是否入库远端

---

# quamm-res 0.54.29 —— 删除节点 WL_DELETE_CONFLICT 修复（f33c46a）

## 已做

1. `_node_fk_ref_tables` 改为动态发现：遍历 metadata 所有指向 `wl_node.node_id` 的外键表并计数，稳定排序返回非空表名。
2. `delete_node` 级联补 `power_res_binding`（power_bindings）/`power_res_inventory`（power_inventory）；删除前动态发现兜底预检，非空即抛 `WL_DELETE_CONFLICT` 并列真实表名；IntegrityError 分支保留。
3. 新增测试 `test_delete_retired_cascades_power_res_tables`、`test_delete_conflict_lists_uncleaned_table_names`；单文件 6 passed。
4. 全量 pytest：改前基线 7 failed/477 passed，改后 7 failed/479 passed，失败集一致（基线为 7 个既有失败，非任务描述的 1 个）。

## 未做 / 待审

- 未 push / tag / 部署 172.16.1.201
- 其他删除路径核查：仅 `app/api/wirelog_router.py::delete_node` 一个调用入口；未发现 retire→delete 批量或 MCP delete 工具复用 `delete_node`，无需同步改动。
