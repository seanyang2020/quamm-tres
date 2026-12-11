# TRES 1.2.5 第三批 —— 版本号显示健壮化 + DB 源配置化(P2) + 硬编码守卫 — 停住等审

> task_id: `t1561`（别名 `tres-1.2.5-batch3`）
> 分支：`feat/ver-config-125` @ worktree `/home/scm/worktree/quamm-res-ver-config`
> 隔离：不 push / 不部署 / 未改 VERSION（保持 1.2.5）/ 未动 main 工作区

## 完成项

1. **任务 A**：`app/_version.py` 代码内兜底常量；`app/constants.py::get_version()` 三级降级
   （code → VERSION 文件 → unknown，不抛异常 + WARNING），`version_info()` 增 `version_source`；
   `/api/version` 契约只增不改。
2. **任务 A 测试**：`tests/test_version_contract.py` 校验 code/文件一致、文件缺失回退 code、
   两者皆缺返回 unknown、接口仍 200（5 例全绿）。
3. **任务 A 前端**：`web/src/App.vue` 抽 `versionLabel` computed；header 与 footer 统一三态
   `v…` / `v1.2.5` / `v?`（失败带 title「版本号获取失败」，绝不渲染半截「v」）。
4. **任务 A 发版守卫**：`scripts/check_release_layout.py` 校验 VERSION / app/_version.py /
   web/dist/index.html；`scripts/release-to-201.sh` 打包后调用，头部注释说明原因。
5. **任务 B**：`app/config.py` 新增 `db_sources` / `db_sources_file` / `db_resolve_cache_ttl_s=60`
   / `db_max_candidates=5` / `db_http_timeout_s=8` / `db_package_pattern`（兼容 .tgz），
   全部只有非地址默认值；`xos_base_url` 与 `mcp_public_url` 默认地址清空。
6. **任务 B 分层**：`app/db_source.py` 用 `get_sources()` + TTL 缓存替代硬编码 `SOURCES`；
   优先级 `RES_DB_SOURCES` > `RES_DB_SOURCES_FILE`(默认 `/etc/quamm-tres/db_sources.toml`)
   > `RES_XOS_BASE_URL` > 无默认；全缺报 `DB_ROOT_NOT_CONFIGURED`（hint 写明变量/文件），
   启动不崩；非法 TOML/别名重复报字段名；`get_sources_info()` 供 `/api/health` 增补
   `db_sources: {configured, aliases, base}`；flash/mcp 统一经 db_source 解析。
7. **任务 B 守卫**：`scripts/check_no_hardcoded_hosts.py`（AST 扫 IPv4/http(s) 字面量，
   行内 `# config-literal: <理由>` 白名单），纳入 `scripts/run_selftest.sh`（仓库无 Makefile）。
8. **任务 B 测试**：`tests/test_db_sources_config.py`（env 覆盖文件、文件覆盖旧变量、全缺、
   非法 TOML/重复别名报字段、.tgz 正则）+ `tests/conftest.py` 统一注入中性源，
   旧 normalize 用例改用 RFC5737/示例域名，不依赖内网 IP。

## 验证

- `bash scripts/run_selftest.sh`：`714 passed`，exit 0（含硬编码守卫 + 全量 pytest）
- `cd web && ./node_modules/.bin/vite build`：exit 0，`web/dist/index.html` 等产物存在
- `python3 scripts/check_release_layout.py .`：exit 0（build 之后）
- `python3 scripts/check_no_hardcoded_hosts.py`：exit 0

## 状态

停住等审。分支提交：`d1625f5`（任务 A）→ `be16bc3`（任务 B）→ `078c6b1`（证据落盘）；
证据修正为最终 HEAD 引用见后续提交。未 push、未部署、未改 VERSION。
