---
task_id: tres-1.2.4
---

## a. 编译/构建

- 命令：`cd web && npm run build`（vite build）
- 退出码：`0`
- 关键结果：产物存在
  - `web/dist/index.html`
  - `web/dist/assets/index-GiS3fng8.css`（378.12 kB）
  - `web/dist/assets/index-D2x2fOpw.js`（1,358.32 kB）
  - 日志：`✓ built in 6.09s`

## b. 改动文件清单

- `VERSION` → `1.2.4`
- `CHANGELOG.md` — `## 1.2.4`
- `app/config.py` — `db_write_warn_s`
- `app/db.py` — 长写事务 WARNING + request endpoint ContextVar
- `app/main.py` — 中间件写入 endpoint
- `app/domain/comres.py` — register/probe_reach/mark_offline 事务隔离
- `app/domain/wirelog.py` — `node_display_client_version` / `display_client_version`
- `app/domain/powerres.py` — `stale` / `stale_since`
- `app/web_auth.py` — `NODE_TOKEN_INVALID` + hint + 去重日志
- `web/src/App.vue` — 客户端版本列、电源陈旧告警
- `tests/conftest.py` — stub 补 `by_id`
- `tests/test_comres_tx_isolation.py`（新）
- `tests/test_node_display_client_version.py`（新）
- `tests/test_require_node_token_hint.py`（新）
- `tests/test_powerres_stale.py`（新）
- `.AGENT_BRIDGE_PROGRESS.md` / `AGENT_BRIDGE_PROGRESS.md`
- `.AGENT_BRIDGE_EVIDENCE.md` / `AGENT_BRIDGE_EVIDENCE.md`

## c. 版本/提交证据

- `VERSION`：`1.2.4`
- `git log -1 --oneline`（写证据前）：`a2f719e docs(bridge): tres-1.2.4 证据指向最终 HEAD`
- 功能提交：`5ea8480 feat(tres): 1.2.4 写事务与探测分离 + 版本列 + token/电源告警`
- `git status --short`：仅本轮 bridge 进度/证据刷新（见随后 commit）
- `git diff --stat 2ccfb0f..a2f719e`：19 files, +883/−252
- Gerrit change：无/不适用（不另 push）

## d. 验证/自测

- 命令：`.venv/bin/python -m pytest tests/ -q --tb=line`
- 退出码：`0`
- 结果：`692 passed, 138 warnings in 206.09s`
- 定向：`tests/test_comres_tx_isolation.py` + version/token/stale → `8 passed`（exit 0）
- 回归：含 `tests/test_comres_reach.py` → `18 passed`（exit 0）
- 构建：`cd web && npm run build` → exit `0`，`web/dist` 产物存在
