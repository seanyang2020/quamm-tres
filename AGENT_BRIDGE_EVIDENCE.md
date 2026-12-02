---
task_id: quamm-res-0.54.32
---

# TRES 0.54.32 —— update manifest 支持节点 token + 包名兼容 elsb

本地 commit 完成；未 push / 未打 tag / 未碰部署目录与 201。VERSION 0.54.31 → 0.54.32。

## a. 编译/构建

```
$ .venv/bin/python -m pytest tests/ -q --tb=line
504 passed, 103 warnings in 99.66s
EXIT:0
产物：无前端构建（纯后端）；测试通过
```

## b. 改动文件清单

- `app/web_auth.py` — NodeIdentity / resolve_node_token / require_login_or_node / actor_of
- `app/api/update_router.py` — cookie|node_token 鉴权；elsb 优先包名；返回 name
- `app/api/packages_router.py` — download 接受 node_token；actor=`node:<id>`
- `tests/test_update_manifest_node_token.py` — 新增 5+ 覆盖用例
- `tests/test_comres_version_policy.py` — manifest 断言补 name
- `tests/conftest.py` — 测试机型字典（生产 seed 不变）
- `tests/test_mcp_http.py` — res_apply 补 agent_info
- `VERSION` / `CHANGELOG.md` — 0.54.32

## c. 版本/提交证据

```
$ cat VERSION
0.54.32

$ git log -1 --oneline
7a73522 feat(0.54.32): update manifest 支持节点 token + 包名兼容 elsb

$ git status --short
（干净）

$ git diff --stat HEAD~1..HEAD
17 files changed, 814 insertions(+), 123 deletions(-)

无 Gerrit change（本地仓库，禁止 push）。
```

## d. 验证/自测

```
$ .venv/bin/python -m pytest tests/test_update_manifest_node_token.py tests/test_comres_version_policy.py tests/test_packages.py -q
19 passed

$ .venv/bin/python -m pytest tests/ -q --tb=line
504 passed, 103 warnings
EXIT:0
```

### A/B/C 落点

- A 节点 token 鉴权：`app/web_auth.py:47` NodeIdentity；`:149` resolve_node_token；`:187` require_login_or_node；`:205` actor_of
- B manifest：`app/api/update_router.py:26` `_PACKAGE_NAMES`；`:46` `_find_client_package`；`:61` get_manifest + `require_login_or_node`
- C download：`app/api/packages_router.py:86` download_package；`:89` require_login_or_node；`:94` actor_of → `node:<id>`
