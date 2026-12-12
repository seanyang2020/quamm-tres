---
task_id: TRES-1.2.14.1
---

# TRES-1.2.14.1 验收证据 —— 占位 build_config 不再误判为已采集指纹

## a. 编译/构建

- 命令：`cd web && npm run build`
- 退出码：`0`
- 关键结果：`dist/index.html` / `dist/assets/index-*.js` / `dist/assets/index-*.css` 生成；vite built in ~7.67s

- 命令：`.venv/bin/python -m pytest tests/ -q`
- 退出码：`0`
- 关键结果：**787 passed**（含 `tests/test_config_state.py` 新用例）

## b. 改动文件清单

- `app/domain/consistency.py` —— android `fingerprinted` 需 `build_type` + (`platform`|`build_id`)；占位 → `unknown`/`config_source=none`
- `app/domain/os_probe.py` —— `apply_probe_to_device` 写 `build_config` 时补 `"source": "getprop"`
- `scripts/backfill_firmware_identity.py` —— 占位不落库；新增 `--clean-placeholder-build-config`
- `tests/test_config_state.py` —— 占位/实测/eng_build/backfill/getprop source 用例
- `VERSION` / `app/_version.py` —— 1.2.14.1（`config-literal` 豁免 semver 误判 IPv4）
- `CHANGELOG.md` —— 1.2.14.1 段

## c. 版本/提交证据

- `git log -1 --oneline`：`d5eccf9 fix(config): 1.2.14.1 占位 build_config 不再误判为已采集指纹`
- `git status --short`：功能已提交；仅无关残留（backup、旧 evidence 镜像）未入本提交
- `git diff --stat`（功能提交）：7 files, +330/-17
- Gerrit change：无/不适用
- 未 push；未重启/未改 10.25 与 201 服务与库

## d. 验证/自测

- 定向：`pytest tests/test_config_state.py tests/test_version_contract.py tests/test_guard_credentials_127.py` → **27 passed**，退出码 0
- 全量：`pytest tests/ -q` → **787 passed**，退出码 0
- `cd web && npm run build` → 退出码 0
- 三新用例口径：
  - 占位 brand/device → `state=unknown` / `config_source=none` / `defconfig_short=None`
  - 实测 platform+build_type=user → `fingerprinted` / `vendor_release`
  - 实测 userdebug+test-keys → `eng_build`
- dry-run 清理（WAL 安全副本）：
  ```
  python -c 'import sqlite3; s=sqlite3.connect("quamm_res.db"); d=sqlite3.connect("/tmp/tres201_fw_1.2.14.1_clean.db"); s.backup(d)'
  .venv/bin/python scripts/backfill_firmware_identity.py --db /tmp/tres201_fw_1.2.14.1_clean.db --clean-placeholder-build-config
  ```
  - 结果：`[DRY-RUN] 将清理 8 台`；保留 `dev_696ab62627`（有 platform/build_id/build_type）
  - 明细：`dev_32027e1ab8` / `dev_dc3196e571` / `dev_556080b9da` / `dev_2f942f3fcd` / `dev_e0b79a4c15` / `dev_8da660604a` / `dev_a006a6f786` / `dev_2eba86a804`
- `check_device` 对上述 9 台副本：8×`unknown/none`，仅 `dev_696ab62627` → `fingerprinted vendor_release getprop Pad_70_WiFi`
