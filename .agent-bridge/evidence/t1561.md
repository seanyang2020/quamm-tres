---
task_id: t1561
---

# TRES 1.2.5 第三批（版本号显示健壮化 + DB 源配置化 + 硬编码守卫）

## a. 编译/构建

- 命令：`cd /home/scm/worktree/quamm-res-ver-config/web && ./node_modules/.bin/vite build`
- 退出码：`0`
- 关键结果：`✓ 1594 modules transformed`、`✓ built in 5.14s`；产物存在：
  - `web/dist/index.html`（406 B）
  - `web/dist/assets/index-GiS3fng8.css`（378.12 kB）
  - `web/dist/assets/index-D2hQQ6bq.js`（1,358.68 kB）
- 命令：`python3 scripts/check_release_layout.py .`（vite build 之后）
- 退出码：`0`；输出：`release 布局 OK：.（VERSION, app/_version.py, web/dist/index.html）`

## b. 改动文件清单

核心实现：

- `app/_version.py`（新增）— 代码内兜底常量 `__version__ = "1.2.5"`
- `app/constants.py` — `_resolve_version()` 三级降级 + `version_source`；不再抛 RuntimeError
- `app/config.py` — 新增 `db_sources` / `db_sources_file` / `db_resolve_cache_ttl_s` / `db_max_candidates` / `db_http_timeout_s` / `db_package_pattern`；`xos_base_url` 与 `mcp_public_url` 默认地址清空
- `app/db_source.py` — `get_sources()` + TTL 缓存替代 `SOURCES`；env/TOML/旧变量分层；`DB_ROOT_NOT_CONFIGURED`；超时/候选上限/包正则来自配置
- `app/api/router.py` — `/api/health` 增 `db_sources: {configured, aliases, base}`
- `app/main.py` — lifespan 启动校验 `validate_sources_config()`（非法配置报字段名；全缺不崩）
- `app/mcp/server.py` — scheme 判定统一用 `db_source.is_http_url()`
- `app/discovery.py` — 公共 DNS 字面量加 `# config-literal:` 白名单注释

前端 / 脚本：

- `web/src/App.vue` — `versionLabel` computed 统一 header `.title-version` 与 `.version-foot` 三态
- `scripts/check_release_layout.py`（新增）— 发版目录三件产物守卫
- `scripts/check_no_hardcoded_hosts.py`（新增）— app/ 硬编码 IPv4/http(s) 字面量守卫
- `scripts/release-to-201.sh` — 打包后调用布局守卫 + 头部原因注释
- `scripts/run_selftest.sh` — 自测前调用硬编码守卫（仓库无 Makefile）

测试：

- `tests/test_version_contract.py`（新增）— 5 例：一致性 / 文件缺失回退 / 文件源 / 双缺 unknown / /api/version 200
- `tests/test_db_sources_config.py`（新增）— 8 例：env>文件>旧变量、全缺、health、非法 TOML、重复别名、.tgz 正则
- `tests/conftest.py` — 统一注入中性 DB 源（不依赖内网 IP）
- `tests/test_db_source_normalize.py` — 去除旧硬编码地址假设，改用示例域名/RFC5737 地址

桥接：

- `.AGENT_BRIDGE_PROGRESS.md` / `.AGENT_BRIDGE_EVIDENCE.md`（含兼容别名 `AGENT_BRIDGE_PROGRESS.md` / `AGENT_BRIDGE_EVIDENCE.md`）
- `.agent-bridge/evidence/t1561.md`

## c. 版本/提交证据

- `VERSION`：`1.2.5`（本轮未修改）
- `git log -1 --oneline`：
  `078c6b1 docs(bridge): t1561 1.2.5 第三批验收证据与进度落盘`
- `git log --oneline -8`（证据修正时；最终 HEAD 为后续「证据修正」提交）：

```
078c6b1 docs(bridge): t1561 1.2.5 第三批验收证据与进度落盘
be16bc3 feat(tres): 1.2.5 DB 源配置化
d1625f5 fix(tres): 1.2.5 版本号显示健壮化
81da918 docs(bridge): t1557 证据修正为最终 HEAD 引用
61845e0 docs(bridge): t1557/tres-1.2.5 验收证据与进度落盘
36cdcaa docs(tres): 1.2.5 版本/CHANGELOG/压测脚本与发版前压测说明
99259ee test(tres): 1.2.5 回归用例
150013b feat(tres): 1.2.5 压测护栏
```

- `git status --short`：干净（无输出）
- `git diff --stat main...HEAD`（代码/测试/证据全量）：

```
22 files changed, 1112 insertions(+), 208 deletions(-)
 .AGENT_BRIDGE_EVIDENCE.md | 143 ++++++++++++-----
 .AGENT_BRIDGE_PROGRESS.md | 58 ++++---
 .agent-bridge/evidence/t1561.md | 134 ++++++++++++++++
 AGENT_BRIDGE_EVIDENCE.md | 143 ++++++++++++-----
 AGENT_BRIDGE_PROGRESS.md | 58 ++++---
 app/_version.py | 1 +
 app/api/router.py | 4 +-
 app/config.py | 14 +-
 app/constants.py | 45 +++++-
 app/db_source.py | 306 +++++++++++++++++++++++++++++++-----
 app/discovery.py | 2 +-
 app/main.py | 5 +
 app/mcp/server.py | 2 +-
 scripts/check_no_hardcoded_hosts.py | 100 ++++++++++++
 scripts/check_release_layout.py | 41 +++++
 scripts/release-to-201.sh | 7 +
 scripts/run_selftest.sh | 2 +
 tests/conftest.py | 24 +++
 tests/test_db_source_normalize.py | 31 ++--
 tests/test_db_sources_config.py | 117 ++++++++++++++
 tests/test_version_contract.py | 60 +++++++
 web/src/App.vue | 23 ++-
```

- 纯代码/测试/脚本（不含桥接证据）：`git diff --stat main...be16bc3` → `17 files changed, 710 insertions(+), 74 deletions(-)`

- Gerrit change：无 / 不适用（本轮不 push）

## d. 验证/自测

- 命令：`bash scripts/run_selftest.sh`（含 `check_no_hardcoded_hosts.py` + 全量 pytest）
  - 退出码：`0`
  - 结果：`714 passed, 140 warnings in 196.51s`；`=== self-test finished, exit=0 ===`
  - 基线（改动前）：`698 passed, 3 skipped`；改动后 +13 新增用例；`web/dist` 构建后原 3 例 skip 转为执行并通过
- 命令：`python3 -m pytest -q tests/test_version_contract.py tests/test_db_sources_config.py tests/test_db_source_normalize.py tests/test_res_db_upgrade_fallback.py tests/test_res_db_upgrade_prune.py`
  - 退出码：`0`；结果：`33 passed`
- 命令：`python3 scripts/check_no_hardcoded_hosts.py`
  - 退出码：`0`；`硬编码地址守卫 OK：.../app 无未豁免的 IPv4/http(s) 字面量`
- 命令：`python3 scripts/check_release_layout.py .`
  - 退出码：`0`

### 部署 201 前需要补的配置项

1. **DB 源（三选一，优先级从高到低）**：
   - `RES_DB_SOURCES`（推荐）：`daily=http://<host>/Daily/XOS/;release=http://<host>/release/XOS/`
   - 或 `/etc/quamm-tres/db_sources.toml`：

     ```toml
     base = "http://<host>/Daily/XOS"
     [sources]
     daily = "http://<host>/Daily/XOS/"
     release = "http://<host>/release/XOS/"
     ```

     （可用 `RES_DB_SOURCES_FILE` 改路径）
   - 或旧变量 `RES_XOS_BASE_URL=http://<host>/Daily/XOS`（继续兼容）
   - 三者都缺：启动不崩，但 DB 源操作报 `DB_ROOT_NOT_CONFIGURED`，`/api/health` 显示 `db_sources.configured=false`
2. **`RES_MCP_PUBLIC_URL`**：原代码硬编码 `http://172.16.10.25:9100/mcp/`，现默认空；务必按实际部署地址设置，否则发凭据邮件里的 MCP URL 为空（本机 `.env` 里是 9102，部署前确认端口）
3. **可选调优（非地址，均有默认值）**：`RES_DB_RESOLVE_CACHE_TTL_S=60`、`RES_DB_MAX_CANDIDATES=5`、`RES_DB_HTTP_TIMEOUT_S=8`、`RES_DB_PACKAGE_PATTERN='CURRENT.*\.(tar\.gz|tgz)$'`
4. **生效方式**：环境变量/启动参数变更需重启服务；TOML 文件改动 TTL（默认 60s）后生效或重启立即生效
5. **发版包**：必须含 `VERSION`、`app/_version.py`、`web/dist/index.html`；`release-to-201.sh` 已加本地守卫
6. `deploy/.env.example` 尚未补 `RES_DB_SOURCES` / `RES_MCP_PUBLIC_URL` 占位项（非本任务要求，地址需现场确定）

### 未做 + 原因

- push / 部署 201：按隔离要求禁止
- Gerrit change 号：不适用（不 push）
- 浏览器实机截图验证三态 UI：无可用浏览器/设备；已通过 `vite build` 与代码审查确认，未伪造截图证据
