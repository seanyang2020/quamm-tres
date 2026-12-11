# TRES 1.2.11 —— 固件品类分区（按 build-info 身份）— 停住等审

## 完成项
1. **数据模型**：ProductType / Device 增 fw_family_* / product_* / board_* / build_config / os_sdk / fw_build_key；`migrate()` 自动补列。
2. **身份键**：`firmware_family.py` 按实机校准 5.3 计算 family/build key；`flag_shared_version` 黄标。
3. **探测**：`os_probe` 用 `/proc/version`；XOS=`DB_` 或 build-info `project=`；版本顺序 system→etc→build-info→DB；`resolve_identity` + `verify_binding`。
4. **API**：`GET /api/firmware/families`；`POST .../probe-os` 返回 identity + binding。
5. **回填**：`scripts/backfill_firmware_identity.py`（dry-run 默认；不覆盖 probe/manual os_kind）。
6. **UI**：`[family_label] 版本` + os_kind→fw_family 两级筛选 + 详情「固件身份」；未动 1.2.8/1.2.9 chips/侧栏。
7. **单测**：`test_fw_identity.py` + 扩展 backfill/os_probe；全量 split 758 passed。

## 待审
- 本地 commit 已做，**未 push / 未部署**。
- 201 生产库不可达；dry-run 用本地 `quamm_res.db`（38 台）。
