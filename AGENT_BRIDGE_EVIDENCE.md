---
task_id: t1282
---

# t1282 放开 usr 手动探测 + 探测失败原因（0.54.28）

本地实现与验证；未 push / tag；未碰 172.16.1.201。

## a. 编译/构建

```
$ cd web && npm run build
vite v5.4.21 building for production...
✓ built in 4.65s
EXIT:0
产物：web/dist/assets/index-WyWm61go.js / index-SGBkjqif.css（dist/ 在 .gitignore，构建已刷新本地）
```

## b. 改动文件清单

- `VERSION` → 0.54.28
- `CHANGELOG.md`
- `app/domain/probe.py`（ProbeResult.error）
- `app/domain/prober_real.py`（可读失败原因）
- `app/domain/catalog.py`（ACL 放开 + last_probe_error 写回）
- `app/domain/patrol.py`（巡检同步写/清 last_probe_error）
- `app/domain/capabilities.py`（adb health.error / reach_ok）
- `app/models.py` / `app/migrations.py`（last_probe_error 列）
- `app/mcp/server.py`（reprobe 文档）
- `web/src/App.vue`（canProbeDevice + 失败原因展示）
- `tests/test_manual_probe_acl_and_error.py`（新建）
- `AGENT_BRIDGE_EVIDENCE.md` / `AGENT_BRIDGE_PROGRESS.md`

## c. 版本/提交证据

```
$ cat VERSION
0.54.28

$ git log -1 --oneline
0b8ff65 feat(probe): usr 可手动探测 + last_probe_error 可读失败原因 (0.54.28)

$ git status --short
?? .agent-bridge/evidence/t1202.md
?? .agent-bridge/evidence/t1222.md
?? .agent-bridge/evidence/t1231.md
?? .agent-bridge/evidence/t1282.md

$ git diff --stat HEAD~1..HEAD
14 files changed, 420 insertions(+), 147 deletions(-)
```

Gerrit change：无/不适用

## d. 验证/自测

```
$ .venv/bin/python -m pytest tests/test_manual_probe_acl_and_error.py tests/test_pending_probe.py tests/test_prober_l3.py tests/test_device_capabilities_api.py -q
25 passed in 3.33s
EXIT:0

$ .venv/bin/python -m pytest tests/ -q --tb=no
7 failed, 477 passed, 91 warnings in 91.50s
EXIT:1（7 条存量失败；与 0.54.27 基线一致，无新增失败）
```

存量失败清单（与基线相同）：
- `tests/test_apply_flow.py::test_list_products_and_whoami`
- `tests/test_apply_flow.py::test_product_metadata_completeness_and_stats`
- `tests/test_mcp_http.py::test_mcp_http_full_flow`
- `tests/test_mcp_http.py::test_mcp_http_list_products_never_empty`
- `tests/test_queue.py::test_apply_by_product_type_queues_in_model_queue`
- `tests/test_registration.py::test_register_20_devices`
- `tests/test_registration.py::test_probe_unreachable_registers_pending`

基线对照：473 passed / 7 failed → 现 477 passed / 7 failed（+4 本版单测）。
