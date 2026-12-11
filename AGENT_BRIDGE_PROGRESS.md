# tres-1.2.4 —— 消除 heartbeat 写锁 500 + 版本列 + 电源陈旧告警 — 停住等审

> task_id: `tres-1.2.4`
> 范围：P0-1 写事务与探测分离、P1-11 客户端版本列、P1-12 token 401 hint、P2-13 电源陈旧；VERSION 1.2.4；不 push / 不部署

## 完成项

1. **P0-1**：register 先 commit 再探测；reach 短会话写回；probe_reach 快照→探测→bulk 回写；mark offline 单条 UPDATE；长写 WARNING（5s）。
2. **P1-11**：列表/详情「客户端版本」=`client_app_version` 优先、回退 `sw_version`；`version_too_old` 仍读 `client_app_version`。
3. **P1-12**：`require_node` 401 带 `NODE_TOKEN_INVALID` + hint；按节点去重 WARNING。
4. **P2-13**：inventory/聚合 `stale`/`stale_since`（3×heartbeat）；Web 显示陈旧分钟 + 设备名/COM。
5. 功能提交：`5ea8480 feat(tres): 1.2.4 写事务与探测分离 + 版本列 + token/电源告警`。

## 验证（会话重建后复跑）

- pytest：`692 passed`（exit 0）
- 定向+reach 回归：`18 passed`（exit 0）
- vite build：exit 0，`web/dist` 产物存在

## 状态

停住等审；本轮不 push / 不部署。
（注：复建时 `origin/main` 已指向既有 HEAD；本轮仅刷新证据，不另 push。）
