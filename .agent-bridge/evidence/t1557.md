---
task_id: t1557
---

# TRES 1.2.5（别名 tres-1.2.5）—— 压测暴露的健壮性/安全/性能缺陷

## a. 编译/构建

- 命令：`cd /home/scm/github_gitee/quamm-res/web && npm run build`（vite build）
- 退出码：`0`
- 关键结果：`✓ 1594 modules transformed`、`✓ built in 5.01s`；产物存在：
  - `web/dist/index.html`（406 B）
  - `web/dist/assets/index-GiS3fng8.css`（378.12 kB）
  - `web/dist/assets/index-D2x2fOpw.js`（1,358.32 kB）
- 命令：`python scripts/loadtest_comres.py --help`（压测脚本 CLI 冒烟）
- 退出码：`0`（参数 `--base-url/--nodes/--ports/--interval/--duration/--rounds/--mode/--prefix/--admin-cookie/--no-cleanup` 可见）

## b. 改动文件清单

核心实现：

- `app/domain/comres.py` — 共用端口校验、`IntegrityError→COMRES_PORT_CONFLICT`、SQLite `ON CONFLICT` 批量 upsert、心跳频率下限、批量路径补齐 fingerprint identity 回填/审计；修复 `expire_all()` 丢失 node 未 flush 改动
- `app/api/comres_router.py` — 写端点 async + `anyio.to_thread.run_sync(limiter)`、可信代理 XFF、限流键 `(peer_ip, client_id)`、pending apply → 202
- `app/domain/comres_apply.py` — 限流 bucket TTL/LRU（10000）、 enroll token 校验、auto_approve 默认 false、每 IP 每日签发上限、动态 `_RATE_LIMIT` 读取
- `app/config.py` — `COMRES_WRITE_CONCURRENCY` / `COMRES_ENROLL_TOKEN` / `COMRES_APPLY_AUTO_APPROVE` / `COMRES_APPLY_DAILY_ISSUE_LIMIT` / `TRES_TRUSTED_PROXIES`
- `app/main.py` — 全局 5xx JSON handler（`TRES_INTERNAL`，endpoint 计数日志）

测试：

- `tests/test_comres_guardrails.py`（新增）— slot=0 / 重复 com_key / 1000 端口 / 2MB client_id / IntegrityError→409 / XFF 不生效 / auto_approve=false→202
- `tests/test_comres_concurrency.py`（新增）— SQLAlchemy event 计数每节点心跳对 `wl_port_binding` 写语句 ≤2
- `tests/conftest.py` — 默认放宽心跳频率、`heartbeat_freq` marker 开启真实限制
- `tests/test_comres_apply.py` / `tests/test_comres_prune.py` — 适配默认 `auto_approve=false`；修复 token_cipher 明文断言假阳性
- `pytest.ini` — 注册 `heartbeat_freq` marker

版本 / 文档 / 脚本：

- `VERSION` — 1.2.4 → 1.2.5（单一真源，经 `app/constants.py:get_version()` 读取；仓库无 pyproject.toml / `__version__` 常量）
- `CHANGELOG.md` — 追加 1.2.5 段
- `README.md` — 新增「发版前压测（COMRes）」
- `scripts/loadtest_comres.py`（新增）— 合并 `tres_scale2.py` / `tres_flood.py`，输出 p50/p95/max/5xx，默认自清理
- `.AGENT_BRIDGE_PROGRESS.md` / `.AGENT_BRIDGE_EVIDENCE.md`（及兼容别名 `AGENT_BRIDGE_PROGRESS.md` / `AGENT_BRIDGE_EVIDENCE.md`）

## c. 版本/提交证据

- `VERSION`：`1.2.5`
- 功能/测试/文档提交（按序）：`150013b` → `99259ee` → `36cdcaa`；证据提交：`61845e0`
- `git log --oneline -5`（证据提交落盘时）：

```
61845e0 docs(bridge): t1557/tres-1.2.5 验收证据与进度落盘
36cdcaa docs(tres): 1.2.5 版本/CHANGELOG/压测脚本与发版前压测说明
99259ee test(tres): 1.2.5 回归用例 - 护栏/并发/apply 适配
150013b feat(tres): 1.2.5 压测护栏 - 校验/批量写/线程池隔离/apply 收紧
63c119d docs(bridge): tres-1.2.4 证据指向最终 HEAD
```

- `git status --short`：干净（无未提交改动）
- `git diff --stat HEAD~4`：`20 files changed, 1662 insertions(+), 192 deletions(-)`（含 bridge 证据；纯代码/测试/文档为 HEAD~3 的 15 files / 1429 insertions / 102 deletions）
- Gerrit change：无 / 不适用（本轮不 push、不部署）

## d. 验证/自测

- 命令：`python -m pytest -q`（全量）
- 退出码：`0`
- 结果：`701 passed, 140 warnings in 220.02s (0:03:40)`（基线 692 passed → 701，新增 9 条）
- 命令：`python -m pytest tests/test_comres_heartbeat.py tests/test_comres_dedupe.py tests/test_comres_fingerprint.py tests/test_comres_location.py tests/test_comres_prune.py tests/test_comres_reach.py tests/test_wirelog_serial_create_gate.py tests/test_comres_guardrails.py tests/test_comres_concurrency.py tests/test_comres_apply.py -q`（回归含 reach + 新增护栏）
- 退出码：`0`
- 结果：`73 passed`
- 命令：`python -m pytest tests/test_comres_guardrails.py tests/test_comres_concurrency.py tests/test_comres_apply.py -q`（1.2.5 定向）
- 退出码：`0`
- 结果：`16 passed`
- 构建：`cd web && npm run build` → 退出码 `0`，`web/dist` 产物存在
