# TRES-1.2.14 —— 探测合并 + 配置列按 os_kind 分派 — 停住等审

## 完成项

1. **探测合并** `catalog.device_probe_registered()`：健康 L3 且有 IP 时同请求调用 `_run_device_os_probe`；返回 `firmware`；L0/L1/L2 不跑固件；固件失败只记 `last_probe_error` 固件分项。`/probe-os` 保留，返回补齐 `fw_family_label` / `fw_build_key` / `config_state`。
2. **配置分派** `consistency.check_device()`：按 os_kind 选源；新增 `config_applicable` / `config_source` / `not_applicable`；Android 包性质 verdict；`os_probe` 补读 `ro.build.tags`。
3. **前端**：配置列按品类渲染（量产包/调试包/老固件/不适用/未采集）；探测成功追加固件行；固件按钮 tooltip「单独重新识别固件」。
4. **验收**：`tests/test_config_state.py`；定向 52 passed；全量 **782 passed**；`npm run build` 0；VERSION 1.2.14；本地提交 `f4113b3`（功能）+ 证据提交，未 push / 未部署 10.25/201。

## 停住等审
