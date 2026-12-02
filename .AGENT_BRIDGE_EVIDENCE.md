---
task_id: quamm-res-0.54.33
---

# TRES 0.54.33 —— COMRes 节点展示客户端上报的位置与接入信息

本地 commit 完成；未 push / 未打 tag / 未碰部署目录与 201。VERSION 0.54.32 → 0.54.33。

## a. 编译/构建

```
$ .venv/bin/python -m pytest tests/ -q --tb=line
508 passed, 103 warnings in 104.81s
EXIT:0

$ cd web && npm run build
vite v5.4.21 building for production...
✓ built in 4.48s
EXIT:0
产物：web/dist/ 已生成（gitignore，需部署时重建）
```

## b. 改动文件清单

- `app/domain/comres.py` — `_merge_location_fields`；register/heartbeat 调用
- `app/domain/wirelog.py` — `_node_location` / `_console_url_effective`；`get_node.location`；`list_nodes` 列字段
- `web/src/App.vue` — 列表「位置」列 + 详情「位置与接入」卡片
- `tests/test_comres_location.py` — 4 例覆盖 A/B
- `VERSION` / `CHANGELOG.md` — 0.54.33

## c. 版本/提交证据

```
$ cat VERSION
0.54.33

$ git log -1 --oneline
2177a8e feat(0.54.33): COMRes 节点展示客户端上报的位置与接入信息

$ git status --short
（干净）

$ git log -1 --oneline   # bridge 证据提交
40e6914 docs(bridge): 0.54.33 验收证据与进展

$ git diff --stat 2177a8e^..2177a8e
6 files changed, 378 insertions(+), 3 deletions(-)

无 Gerrit change（本地仓库，禁止 push）。
```

## d. 验证/自测

```
$ .venv/bin/python -m pytest tests/test_comres_location.py -q
4 passed
EXIT:0

$ .venv/bin/python -m pytest tests/ -q --tb=line
508 passed, 103 warnings
EXIT:0
```

### A~D 落点

- A 接收持久化：`app/domain/comres.py:135` `_merge_location_fields`；`:1735` register；`:1792` heartbeat
- B API：`app/domain/wirelog.py:669` `_console_url_effective`；`:683` `_node_location`；`:768` `get_node.location`；`:887-890` `_node_brief` 列表字段
- C 前端：`web/src/App.vue:1799` `wlNodeLocationText`；`:6630` 列表「位置」列；`:6721` 「位置与接入」卡片
- D 版本：`VERSION` → 0.54.33；测试 `tests/test_comres_location.py`

### 部署

**需要重建 web/dist**（改了 `web/src/App.vue`；本地 `npm run build` 已成功，dist 在 gitignore）。
