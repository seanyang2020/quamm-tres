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
  - 日志：`✓ built in 7.25s`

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

## c. 版本/提交证据

- `VERSION`：`1.2.4`
- `git log -1 --oneline`：`42a8083 docs(bridge): tres-1.2.4 构建/测试验收证据`
- 功能提交：`5ea8480 feat(tres): 1.2.4 写事务与探测分离 + 版本列 + token/电源告警`
- `git status --short`：干净（无未提交改动）
- `git diff --stat 2ccfb0f..HEAD`：19 files（含 bridge 证据）
- Gerrit change：无/不适用（本地 commit，未 push）

## d. 验证/自测

- 命令：`.venv/bin/python -m pytest tests/ -q --tb=line`
- 退出码：`0`
- 结果：`692 passed, 138 warnings in 260.91s`
- 基线：684 passed → 本轮 692 passed（新增用例通过）
- 定向：`tests/test_comres_tx_isolation.py` 等 25 passed（含 register_reach / reach 回归）
