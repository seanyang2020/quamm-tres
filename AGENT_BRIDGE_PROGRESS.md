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
