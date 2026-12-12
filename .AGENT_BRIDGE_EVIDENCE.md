---
task_id: TRES-1.2.14
---

# TRES-1.2.14 验收证据 —— 探测合并 + 配置列按 os_kind 分派

## a. 编译/构建

- 命令：`cd web && npm run build`
- 退出码：`0`
- 关键结果：`dist/index.html` / `dist/assets/index-*.js` / `dist/assets/index-*.css` 生成；vite built in ~5.4s

## b. 改动文件清单

- `app/domain/consistency.py` —— `check_device` 按 os_kind 分派；新增 `config_applicable` / `config_source` / `not_applicable`；Android 包性质 verdict
- `app/domain/catalog.py` —— `device_probe_registered` L3 合并固件探测；`device_probe_os` 返回补齐 `fw_family_label` / `fw_build_key` / `config_state`
- `app/domain/os_probe.py` —— `_read_android_props` 补读 `ro.build.tags`
- `app/domain/firmware_family.py` —— `build_config` 写入 `build_tags`
- `web/src/App.vue` —— 配置列按品类渲染；探测提示追加固件行；固件按钮 tooltip
- `tests/test_config_state.py` —— 新建（os_kind 分派 + 探测合并）
- `VERSION` / `app/_version.py` —— 1.2.14
- `CHANGELOG.md` —— 1.2.14 段

## c. 版本/提交证据

- `git log -1 --oneline`：`f4113b3 feat(config): 1.2.14 探测合并固件识别 + 配置列按 os_kind 分派`
- `git status --short`：仅证据/进度与无关残留（backup、旧 evidence 镜像）未入本功能提交
- `git diff --stat`（功能提交相对上一 HEAD）：9 files, +765/-101
- Gerrit change：无/不适用
- 未 push；未部署/未改 10.25 或 201 服务与库

## d. 验证/自测

- 定向：`.venv/bin/python -m pytest tests/test_config_state.py tests/test_consistency_duplicate.py tests/test_pending_probe.py tests/test_manual_probe_acl_and_error.py tests/test_fw_identity.py tests/test_os_probe.py -q` → **52 passed**，退出码 0
- 版本契约修复后：`tests/test_version_contract.py tests/test_config_state.py` → **19 passed**，退出码 0
- 全量：`.venv/bin/python -m pytest tests/ -q` → **782 passed**，退出码 0（221.84s）
- `cd web && npm run build` → 退出码 0

### check_device 新旧字段对照

| 字段 | 旧 | 新 |
|---|---|---|
| `state` | fingerprinted / legacy / unknown | + `not_applicable`；按 os_kind 分派 |
| `config_applicable` | 无 | bool |
| `config_source` | 无 | `build_info` / `getprop` / `none` |
| `verdict`（android） | 沿用 XOS defconfig 逻辑 | `vendor_release` / `eng_build` / `unknown` |
| `defconfig_short`（android） | 无/不适用 | `product.device` |
| `sha8`（android） | eng_config sha | `fw_family_key` 前 8 位 |
| `build_config` | 无（在 check 结果里） | android 时附带解析结果 |

### 安卓设备点探测/固件后的实际展示

对已写入 `build_config={brand,device,build_type=user,...}` 的 Android 设备：配置列显示绿色「量产包」（tooltip：brand/device/platform/build_type/build_id）；点「探测」且健康 L3 时 toast 形如 `探测成功 L3 · [Android·OSCAL-Pad_70_WiFi] 14`；点「固件」单独重探，提示含 `fw_family_label`，不再因缺 `/etc/build-info` 显示「老固件」。
