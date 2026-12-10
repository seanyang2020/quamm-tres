---
task_id: tres-1.2.3
---

## a. 编译/构建

- 命令：`cd web && ./node_modules/.bin/vite build`
  - 退出码：`0`
  - 关键结果：`dist/index.html` / `dist/assets/index-*.js|css` 已生成（~6.7s）
- 命令：`.venv/bin/python -m pytest -q tests/test_comres_register_reach.py tests/test_comres_reach.py tests/test_node_res.py`
  - 退出码：`0`
  - 关键结果：`34 passed`（约 12.7s）
- 命令：`.venv/bin/python -m pytest -q`
  - 退出码：`0`
  - 关键结果：`684 passed`（约 230s；基线 677 + 新增 7）

## b. 改动文件清单

- `app/domain/comres.py` — register 即时探测 / `_upsert` 返回 needs_probe / `reach` 响应
- `app/config.py` — `comres_reach_interval_s` 默认 60
- `app/workers/main.py` — reach job 变更日志 helper
- `app/domain/node_res.py` — `_tcp_com_item` 暴露 `reach_*`
- `web/src/App.vue` — `reach_ok===false` 「不可达」徽标 + tooltip
- `tests/test_comres_register_reach.py` — 新增 7 条
- `tests/test_comres_reach.py` / `tests/conftest.py` / `pytest.ini` — 存量未测语义 + 默认跳过即时探测
- `VERSION` → `1.2.3`
- `CHANGELOG.md` — `## 1.2.3`
- `docs/node-res-resource-status.md` — reach_* 字段表
- `.AGENT_BRIDGE_EVIDENCE.md` / `.AGENT_BRIDGE_PROGRESS.md`（及兼容名）

未改：DB schema、部署 env、未 push / 未部署。

## c. 版本/提交证据

- `VERSION`：`1.2.3`
- `git log -1 --oneline`：`c5ae960 feat(comres): register 即时可达探测 + reach 60s + 1.2.3`
- `git status --short`：空工作树
- `git diff --stat`：空（相对 HEAD）
- Gerrit：无/不适用
- 未 push / 未部署

### register 响应 `reach` 示例

```json
{
  "ok": true,
  "node_id": "wl…",
  "heartbeat_interval_s": 3600,
  "ports": [
    {"com": "COM1", "slot": 1, "endpoint": "tcp://10.9.50.1:9001",
     "allocated": false, "bound": false, "reach_ok": false}
  ],
  "reach": {
    "checked": 1,
    "ok": 0,
    "failed": [
      {"com": "COM1", "slot": 1,
       "endpoint": "tcp://10.9.50.1:9001", "error": "timeout"}
    ]
  }
}
```

## d. 验证/自测

```
.venv/bin/python -m pytest -q tests/test_comres_register_reach.py
→ 7 passed, exit 0

.venv/bin/python -m pytest -q
→ 684 passed, exit 0

cd web && ./node_modules/.bin/vite build
→ exit 0, dist 产物存在
```
