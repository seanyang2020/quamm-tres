# TRES 1.2.5 —— 压测暴露的健壮性/安全/性能缺陷 — 停住等审

> task_id: `t1557`（别名 `tres-1.2.5`）
> 范围：P0-1..P0-6、P1-7..P1-10 全部落地；VERSION 1.2.5；不 push / 不部署

## 完成项

1. **P0-1**：register/heartbeat 共用 `validate_comres_ports`（slot≥1、com≤64、ports≤256、com/com_key/endpoint 去重 → 400 `COMRES_DUP_PORT`）。
2. **P0-2**：`IntegrityError` → rollback → 409 `COMRES_PORT_CONFLICT`（附 com/com_key）。
3. **P0-3**：每节点 SQLite `ON CONFLICT(node_id, com_key) DO UPDATE` 批量 upsert + offline 单语句；心跳对 `wl_port_binding` 写语句 ≤2（SQLAlchemy event 验证）。
4. **P0-4**：comres 写端点 async + `anyio.to_thread.run_sync(limiter)`，写并发上限 `COMRES_WRITE_CONCURRENCY=8`；读端点不受影响。
5. **P0-5**：XFF 仅 `TRES_TRUSTED_PROXIES` 可信代理采信；限流键 `(peer_ip, client_id)`；bucket TTL + 10000 LRU。
6. **P0-6**：`COMRES_ENROLL_TOKEN`（空=不校验）；`COMRES_APPLY_AUTO_APPROVE` 默认 false（pending→202 + request_id）；每 IP 每日签发上限 20。
7. **P1-7**：同节点 `max(interval_s/3, 1s)` 重复心跳 → 429 `COMRES_HEARTBEAT_TOO_FREQUENT`。
8. **P1-8**：全局 5xx → `{"detail":{"code":"TRES_INTERNAL","message":"内部错误"}}`，按 endpoint 计数日志。
9. **P1-9**：`scripts/loadtest_comres.py` 入仓（参数化 + p50/p95/max/5xx + 自清理）；README 新增「发版前压测」。
10. **P1-10**：`tests/test_comres_guardrails.py`、`tests/test_comres_concurrency.py` 及既有 apply/prune 用例适配。
11. 版本：VERSION 1.2.4→1.2.5；CHANGELOG 追加 1.2.5 段。

## 续跑修复（本轮关键）

- 修正 `session.expire_all()` 丢弃 node 未 flush 改动导致 33 条既有用例回归 → 改 `populate_existing()` 定向刷新。
- 批量 upsert 补齐 fingerprint identity 回填与变更审计（对齐 ORM 路径）。
- `check_rate_limit` 改为调用时读取 `_RATE_LIMIT`（修复 monkeypatch 失效）。
- 修复 token_cipher 明文断言偶发假阳性；注册 `heartbeat_freq` marker；prune 用例显式开启 auto_approve。
- 分组提交：`150013b`（核心）、`99259ee`（测试）、`36cdcaa`（版本/文档/脚本）。

## 验证

- pytest 全量：`701 passed`（exit 0）
- 定向回归（含 reach + 护栏 + 并发）：`73 passed`（exit 0）
- vite build：exit 0，`web/dist` 产物存在

## 状态

停住等审；本轮不 push / 不部署。`git status --short` 干净。
