---
task_id: TRES-1.0.1
---

# TRES 1.0.1 —— comres 忽略语义 + 陈旧占位 TTL —— 验收证据

## a. 编译/构建

- 命令：`cd web && npm run build`
- 退出码：`0`
- 关键结果：`✓ built in 4.46s`；产物 `web/dist/index.html`、`web/dist/assets/index-CIghsI5V.js`、`web/dist/assets/index-CvOKGYJt.css`

- 命令：`.venv/bin/python -m pytest tests -q --tb=line`
- 退出码：`0`
- 关键结果：`603 passed, 113 warnings in 154.49s (0:02:34)`

## b. 改动文件清单

- `VERSION`
- `CHANGELOG.md`
- `app/config.py`
- `app/domain/catalog.py`
- `app/domain/comres.py`
- `app/domain/comres_prune.py`
- `app/api/router.py`
- `app/api/comres_router.py`
- `web/src/App.vue`
- `tests/test_comres_purge.py`
- `tests/test_comres_placeholder_ttl.py`（新增）
- `.AGENT_BRIDGE_PROGRESS.md`
- `.AGENT_BRIDGE_EVIDENCE.md`

## c. 版本/提交证据

- `VERSION`：`1.0.1`
- `git log -1 --oneline`：`7bd0b8b chore(1.0.0): 与 deskserialhub 同步定版 V1.0.0`（功能尚未 commit）
- `git status --short`：`M` 上列业务文件 + `?? tests/test_comres_placeholder_ttl.py`
- `git diff --stat`：约 10 文件、+360/-99（含证据文件前）
- Gerrit change：无/不适用

## d. 验证/自测

### 单测

```
.venv/bin/python -m pytest tests -q --tb=line
→ 603 passed, 113 warnings in 154.49s (0:02:34)  exit=0
```

### 201 一次性修复（dev_c8c1975316）

- 备份：`sqlite3 … ".backup /home/dbtest/quamm_res.db.bak-1001"` 成功（19816448 bytes）
- BEFORE：`status=offline`；tombstone 仅 `port:wld4e3871fd3f43f1f:1a86:7523:1-9.2`
- AFTER DB：`status=ignored`；新增 `mac:88003377c4ef|device`；端口规则保留
- AFTER API：`GET /api/devices` total=53，hits=`[]`；`?status=ignored` 命中 `dev_c8c1975316`

### deskserialhub PowerCom 评审（只读，main 5de0b76）

见交付正文第三节。
