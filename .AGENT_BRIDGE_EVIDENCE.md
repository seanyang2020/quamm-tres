---
task_id: tres-1.2.1
---

## a. 编译/构建

- 命令：`.venv/bin/python -m pytest -q`
  - 退出码：`0`
  - 关键结果：`674 passed`（约 210s；基线 670 + 新增 `tests/test_lease_heartbeat.py` 4 条）
- 命令：`cd web && npm run build`
  - 退出码：`0`
  - 关键结果：`✓ built in 5.51s`；产物 `web/dist/index.html`、`web/dist/assets/index-C7FW8qfu.js`、`web/dist/assets/index-GiS3fng8.css`（gitignore，未提交）

## b. 改动文件清单

- `app/domain/leasing.py` — `renew()` 刷新 `last_heartbeat_at`；`heartbeat()` 返回补 `ttl_minutes`/`next_heartbeat_by`；`res_apply` 心跳块补 `how_to`/`effective_deadline_rule`/`ttl_minutes`
- `app/mcp/server.py` — `res_health` 心跳块对齐；`res_renew`/`res_heartbeat` docstring
- `web/src/App.vue` — TTL > interval+grace 只读提示
- `tests/test_lease_heartbeat.py`（新增）— renew/scan/health/apply 四项
- `VERSION` → `1.2.1`
- `CHANGELOG.md` — `## 1.2.1 — 心跳/续约一致性修复`
- `.AGENT_BRIDGE_EVIDENCE.md` / `.AGENT_BRIDGE_PROGRESS.md`

未提交：`web/dist/**`；未 push；未部署。未改 `heartbeat_scan` 阈值语义。

## c. 版本/提交证据

- `VERSION`：`1.2.1`
- 提交：`fix(lease): 心跳/续约一致性修复 + 1.2.1`（以 `git log -1 --oneline` 为准）
- `git status --short`：提交后空工作树（dist 未跟踪）
- `git diff --stat`：空（提交后）
- Gerrit：无/不适用
- 未 push / 未部署

### lease_max 取舍

- `renew` 仍按 `extra_minutes` 延长并夹 `now + lease_max`；`heartbeat` 仍按 TTL 顺延并夹同一 `lease_max`。
- 两者上限口径统一为现有 `lease_max`；未让 renew 改走 heartbeat 的 TTL 顺延公式（续约语义保持「加时长」）。

## d. 验证/自测

```
.venv/bin/python -m pytest tests/test_lease_heartbeat.py -q
→ 4 passed, exit 0

.venv/bin/python -m pytest -q
→ 674 passed, exit 0（约 210s）

cd web && npm run build
→ exit 0；✓ built in 5.51s；dist 已生成（未提交）
```
