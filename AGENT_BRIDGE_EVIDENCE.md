---
task_id: knock-devicetype-120
---

## a. 编译/构建

- 命令：`cd web && npm run build`
  - 退出码：`0`
  - 关键结果：`✓ built in 4.91s`；产物 `web/dist/index.html`、`web/dist/assets/index-BhTkj9E3.js`、`web/dist/assets/index-GiS3fng8.css`（gitignore，未提交）

- 命令：`.venv/bin/python -m pytest -q`
  - 退出码：`0`
  - 关键结果：`656 passed`（约 190s；含 knock match / probe v2）

## b. 改动文件清单

- `app/config.py`
- `app/runtime_config.py`
- `app/domain/device_recovery.py`
- `app/domain/probe.py`
- `app/domain/patrol.py`
- `app/domain/catalog.py`
- `app/domain/leasing.py`
- `web/src/App.vue`
- `tests/test_knock_match.py`（新增）
- `tests/test_knock_probe_v2.py`
- `.AGENT_BRIDGE_EVIDENCE.md`
- `.AGENT_BRIDGE_PROGRESS.md`

## c. 版本/提交证据

- 功能提交：`027118c feat(knock): 名单支持按设备类型匹配并透传探测链路`
- tip：`docs(bridge): 续跑复验证据（pytest 656 / npm build）`（以 `git log -1 --oneline` 为准）
- `git status --short`：（空；web/dist 未跟踪）
- `git diff --stat b97df59..027118c`：10 files, +622/−78（源码/测试/前端；不含后续 bridge 文档）
- VERSION 仍为 `1.1.1`（未改）；CHANGELOG 未改
- Gerrit：无/不适用
- 未 push / 未部署

## d. 验证/自测

```
.venv/bin/python -m pytest tests/test_knock_match.py tests/test_knock_probe_v2.py -q
→ 18 passed, exit 0（约 3.6s）

.venv/bin/python -m pytest -q
→ 656 passed, exit 0（约 190s）

cd web && npm run build
→ exit 0；dist 已生成（未提交）
```

续跑说明：主跑超时后于同分支复验；实现与功能提交已齐全，本轮仅刷新证据并停住等审。
