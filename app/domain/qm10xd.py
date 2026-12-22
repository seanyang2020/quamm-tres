"""Serial recovery is opt-in. Discovery and DB selection never reboot a board."""

import re
from urllib.error import URLError

from app import db_source
from app.domain import consistency, recovery_kits
from qm10xd_uboot_ota_kit.profiles import BAOWEI, XV_CONFIGS
from app.domain import flash, lease_serial, serial
from app.domain.catalog import DomainError
from app.models import Device, Lease, ProductType


def device_hint(device, channel):
    config = consistency._load_eng_config(device).get("build_info")
    return hint(
        device.model_class,
        channel,
        config.get("gz_filename") if isinstance(config, dict) else None,
    )


def hint(model, channel, defconfig=None):
    xv = model in XV_CONFIGS and defconfig in XV_CONFIGS[model]
    family = "qm10xv" if xv else "qm10xd"
    nand = model == "study_lv"
    cap = channel.get("capabilities") or {}
    if (
        (model != "framex" and not xv)
        or channel.get("baud") != 115200
        or cap.get("provider") != "deskserialhub"
        or not cap.get("live_baudrate")
        or "xmodem1k" not in cap.get("modem", {}).get("protocols", [])
    ):
        return None
    return {
        "profile": f"qm10xv-{model}-" + ("nand128" if nand else "nor16")
        if xv
        else "qm10xd-framex-nor16",
        "model": model,
        "defconfig": defconfig,
        "validation": "ram_transfer"
        if defconfig == BAOWEI and nand
        else ("offline" if xv else "hardware"),
        "tool": f"res_{family}_recovery",
        "kit": recovery_kits.metadata(family),
        "protocol": "xmodem1k",
        "console_baud": 115200,
        "transfer_baud": 1500000,
        "requires": [
            "GRANTED",
            "uboot#",
            "loadx",
            "go",
            "crc32",
            "cp",
            "mw",
            "nand" if nand else "sf",
        ],
        "write_partitions": (
            ["boot", "system", "rootfs"] if nand else ["kernel", "rootfs"]
        )
        if xv
        else ["kernel-dtb", "logo", "rootfs"],
        "preserve": ["ddr-parameter", "uboot-env", "ramboot", "uboot", "misc", "data"]
        + (["logo", "recovery", "cache", "padding"] if nand else ["oem"])
        if xv
        else [
            "boot-spl",
            "ukey",
            "boot-uboot",
            "misc",
            "data",
            "factory",
            "env",
        ],
        "steps": [
            "先用 res_recover 做只读诊断，确认需要系统恢复",
            "按机型查询 res_firmware_versions，明确选择构建号和变体",
            f"用 res_{family}_recovery 核对租约、串口、电源和 DB 校验值",
            "用 kit 在 RAM 校验，明确确认后才写入，回读 CRC 后重启",
        ],
    }


def packages(product, version):
    if not re.fullmatch(r"[0-9]{1,12}", version):
        raise DomainError("INVALID_VERSION", "请指定 Jenkins 数字构建号")
    project = flash._require_project(product)
    base, _ = flash._project_url(project)
    url = base.rstrip("/") + "/" + version + "/"
    features = flash._product_features(product)
    try:
        sums = flash._http_get(url + "SHA256SUMS")
    except (URLError, OSError) as exc:
        if getattr(exc, "code", None) == 404 and product.type_code in XV_CONFIGS:
            rows = db_source.list_packages(url, features)
            choices = [
                {
                    "name": row["name"],
                    "url": url + row["name"],
                    "sha256": None,
                    "requires_sha256": True,
                }
                for row in rows
                if re.fullmatch(
                    rf"CURRENT[\w.-]*_J{version}_[\w.-]+\.tar\.gz", row["name"]
                )
            ]
            if choices:
                return choices
        raise DomainError(
            "SOURCE_UNAVAILABLE", "未能读取该 DB 版本的 SHA256SUMS"
        ) from exc
    result = []
    for line in sums.splitlines():
        match = re.fullmatch(r"([0-9a-fA-F]{64})\s+\*?(CURRENT[\w.-]*\.tar\.gz)", line)
        if not match:
            continue
        digest, name = match.groups()
        if not db_source.matches_features(name, features):
            continue
        build = re.search(r"_J(\d+)_", name)
        if build and build[1] != version:
            continue
        result.append({"name": name, "url": url + name, "sha256": digest.lower()})
    if not result:
        raise DomainError("NO_PACKAGE", "无符合机型过滤条件且带 SHA256 的固件")
    return result


def recovery(session, auth, lease_id, slot, node_id, version=None, family="qm10xd"):
    from app.domain import bundle

    # Use the same credential, lease, node and binding checks as all serial tools.
    status = lease_serial.invoke(session, auth, lease_id, slot, node_id, "status")
    lease = session.get(Lease, lease_id)
    device = session.get(Device, lease.device_id)
    channels = bundle.device_bundle(session, device.device_id)["channels"]["serial"]
    channel = next(
        (
            c
            for c in channels
            if c["source"]["node_id"] == node_id and c["source"]["slot"] == slot
        ),
        None,
    )
    plan = device_hint(device, channel or {})
    if not plan or plan["tool"] != f"res_{family}_recovery":
        raise DomainError("SERIAL_UNSUPPORTED", "机型、固件指纹或串口不匹配恢复配置")
    caps = serial.caps(session, device.device_id)
    power = [p for p in caps["ports"] if p["enabled"] and p["role"] == "power"]
    cycle = (
        len(power) == 1
        and not power[0]["shared"]
        and "power_cycle" in caps["power"]["actions"]
    )
    plan.update(
        device_id=device.device_id,
        lease_id=lease_id,
        slot=slot,
        node_id=node_id,
        serial_status=status,
        dedicated_power_cycle=cycle,
        power_tool="res_serial_action" if cycle else None,
        packages=[],
    )
    if version is not None:
        product = session.get(ProductType, device.model_class)
        if not product:
            raise DomainError("UNKNOWN_TARGET", "机型未注册")
        plan["packages"] = packages(product, version)
    return plan
