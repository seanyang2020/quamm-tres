"""固件品类（fw_family）与构建（fw_build）身份键（v1.2.11）。

key 定义以实机校准 5.3 为准：
  linux:   sha1("linux" | project | platform | defconfig_short | config_sha256[:16])
  android: sha1("android" | brand | product.device | board.platform | build.type)
展示铁律：任何接口返回 ``[family_label] 版本``，禁止裸版本号。
"""
from __future__ import annotations

import hashlib
import re
from collections import Counter, defaultdict
from typing import Any, Iterable, Mapping


def _s(v: Any) -> str:
    if v is None:
        return ""
    return str(v).strip()


def _sha1_parts(*parts: str) -> str:
    payload = "|".join(_s(p) for p in parts)
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()


def defconfig_short(name: str | None) -> str | None:
    """project_framex_defconfig / product/x/project_y_defconfig → 短名。"""
    if not name:
        return None
    n = name.strip().replace("\\", "/")
    if "/" in n:
        n = n.rsplit("/", 1)[-1]
    if n.startswith("project_"):
        n = n[len("project_") :]
    if n.endswith("_defconfig"):
        n = n[: -len("_defconfig")]
    return n or None


def linux_family_key(
    *,
    project: str | None,
    platform: str | None,
    defconfig_short_name: str | None,
    config_sha256: str | None,
) -> str:
    sha16 = _s(config_sha256)[:16]
    return _sha1_parts(
        "linux",
        _s(project),
        _s(platform),
        _s(defconfig_short_name),
        sha16,
    )


def linux_build_key(
    family_key: str,
    *,
    project_git: str | None,
    built_at: str | None,
    host: str | None,
) -> str:
    return _sha1_parts(family_key, _s(project_git), _s(built_at), _s(host))


def android_family_key(
    *,
    brand: str | None,
    product_device: str | None,
    board_platform: str | None,
    build_type: str | None,
) -> str:
    return _sha1_parts(
        "android",
        _s(brand),
        _s(product_device),
        _s(board_platform),
        _s(build_type),
    )


def android_build_key(
    family_key: str,
    *,
    build_id: str | None,
    incremental: str | None,
    date_utc: str | None,
) -> str:
    return _sha1_parts(family_key, _s(build_id), _s(incremental), _s(date_utc))


# ---------------------------------------------------------------------------
# 1.2.12 family 标签归一化
#
# 仅收敛「同族异写」：大小写折叠、`_`→`-`、去空格；命中下面别名表才改规范写法，
# 未知 token 只做机械归一，不猜族。别名表的 key 必须是归一后的形态（小写/连字符）。
# ---------------------------------------------------------------------------

FAMILY_ALIAS: dict[str, str] = {
    # liteIPC：project 写法 liteipc / liteIPC 是同一族；
    # nor4m 是不同 defconfig，仍是独立 family（仅把大小写收敛为 liteIPC）。
    "liteipc": "liteIPC",
    "liteipc-nor4m": "liteIPC-nor4m",
    # esl2 三个变体：esl2 自身保持；hk/skw 的 project 与 defconfig 写法收敛到下划线规范名。
    "esl2-hk": "esl2_hk",
    "esl2-skw": "esl2_skw",
    # study_lv：debug / 宝位 debug 只是子标签（保留在 build_config.family_sub_label），
    # 不另立 family，统一收敛到 study_lv。
    "study-lv": "study_lv",
    "study-lv-debug": "study_lv",
    "study-lv-study-baowei-debug": "study_lv",
    # framex_106D：defconfig 大小写与分隔符写法收敛。
    "framex-106d": "framex_106D",
}

# qmipcsdk 是 SDK 包名而非品类维度：回填时忽略 project_name，回退 model_class。
SDK_PACKAGE_PROJECTS: frozenset[str] = frozenset({"qmipcsdk"})

_BOARD_SUFFIX_RE = re.compile(r"^(.*?)-(v\d+)$", re.I)


def _family_token_key(token: str) -> str:
    """机械归一：去空格 → 小写 → `_`→`-`（用于别名表查询）。"""
    return _s(token).strip().lower().replace("_", "-").replace(" ", "")


def is_sdk_package(name: str | None) -> bool:
    """是否 SDK 包名（不可作为 family 的 project 维度）。"""
    return _family_token_key(name or "") in SDK_PACKAGE_PROJECTS


def normalize_family_token(token: str) -> str:
    """归一化单个 family token；命中别名表取规范写法，否则只做机械归一。

    别名值（如 ``esl2_hk`` / ``liteIPC``）按表原样返回，不二次归一，保证幂等。
    """
    key = _family_token_key(token)
    return FAMILY_ALIAS.get(key, key)


def normalize_family_label(label: str) -> str:
    """归一化完整 family 标签的品类部分（``XOS·`` / ``Linux·`` 前缀保留）。

    整体作为一个 token 查别名表（这样 ``esl2-hk`` 这类跨段别名才能命中）；
    末尾 ``-V03`` 板号后缀不参与 family 归一，单独保留。
    未命中别名表的 token 保持原样——只收敛「已知同族异写」，不改写
    ``QMA1开发板`` / ``北觅 IPC`` 这类专名。``normalize_family_token`` 本身仍
    按定义做机械归一，供需要逐 token 处理的调用方使用。
    """
    raw = _s(label)
    if "·" not in raw:
        key = _family_token_key(raw)
        return FAMILY_ALIAS.get(key, raw)
    prefix, rest = raw.split("·", 1)
    board = ""
    m = _BOARD_SUFFIX_RE.match(rest)
    if m:
        rest, board = m.group(1), m.group(2)
    key = _family_token_key(rest)
    canonical = FAMILY_ALIAS.get(key, rest)
    if board:
        canonical = f"{canonical}-{board}"
    return f"{prefix}·{canonical}"


def linux_family_label(
    *,
    project: str | None,
    defconfig_short_name: str | None = None,
    board_id: str | None = None,
    os_kind: str = "linux_xos",
) -> str:
    """人读标签：XOS·framex / XOS·liteIPC-nor4m-V03 / Linux·ubuntu。"""
    proj = _s(project) or "unknown"
    if os_kind == "linux":
        return f"Linux·{proj}"
    bits = [proj]
    dc = _s(defconfig_short_name)
    # 短名若已含项目名则避免重复；nor4m / QuaDevice_nor4m 保留配置后缀
    if dc and dc.lower() != proj.lower():
        # project_QuaDevice_nor4m → 取 nor4m 类尾巴；否则整段
        m = re.search(r"(nor\d+m|nand\d+m)", dc, re.I)
        if m:
            bits.append(m.group(1))
        elif not dc.lower().startswith(proj.lower()):
            bits.append(dc)
        else:
            # QuaDevice_nor4m 已带配置
            tail = dc[len(proj) :].lstrip("_-") if dc.lower().startswith(proj.lower()) else dc
            if tail:
                bits.append(tail)
    bid = _s(board_id)
    if bid:
        bits.append(bid if bid.upper().startswith("V") else bid)
    return "XOS·" + "-".join(bits)


def android_family_label(
    *,
    brand: str | None,
    product_device: str | None,
    from_fallback: bool = False,
) -> str:
    """Android·OSCAL-Pad_70_WiFi / Android·Redmi-flame。

    ``from_fallback``：family 来自 product_type / model_class 回退（未经 probe），
    此时只有 device 可用，标签为 ``Android·<device>(待探测)``，不再拼 ``android-`` 前缀。
    """
    b = _s(brand) or "unknown"
    d = _s(product_device) or "unknown"
    if from_fallback:
        return f"Android·{d}(待探测)"
    return f"Android·{b}-{d}"


def format_firmware_display(
    family_label: str | None,
    version: str | None,
    *,
    os_kind: str | None = None,
) -> str:
    """展示铁律：``[label] 版本``；无版本则 ``[label] 未采集``（勿用 —）。永不返回裸版本。"""
    label = _s(family_label)
    if not label:
        kind = _s(os_kind) or "unknown"
        if kind == "linux_xos":
            label = "XOS·unknown"
        elif kind == "android":
            label = "Android·unknown"
        elif kind == "linux":
            label = "Linux·unknown"
        elif kind == "nuttx":
            label = "NuttX·unknown"
        elif kind == "rtthread":
            label = "RT·unknown"
        else:
            label = "待识别"
    ver = _s(version)
    return f"[{label}] {ver}" if ver else f"[{label}] 未采集"


def identity_from_linux_config(
    build_info: Mapping[str, Any] | None,
    *,
    board_id: str | None = None,
    product_name: str | None = None,
    os_kind: str = "linux_xos",
    db_config: Mapping[str, Any] | None = None,
) -> dict:
    """从 /etc/build-info 或 TRES config 指纹构造 linux 身份。"""
    bi = dict(build_info or {})
    cfg = dict(db_config or {})

    project = (
        _s(bi.get("project"))
        or _s(cfg.get("project"))
        or _s(product_name)
        or _s(cfg.get("product_name"))
        or _s(board_id)
    )
    platform = _s(bi.get("platform")) or _s(cfg.get("platform"))
    gz = _s(bi.get("gz_filename")) or _s(bi.get("defconfig_src")) or _s(cfg.get("defconfig"))
    short = (
        _s(cfg.get("defconfig_short"))
        or defconfig_short(gz)
        or _s(cfg.get("defconfig_short"))
    )
    sha = _s(bi.get("config_sha256")) or _s(cfg.get("config_sha256")) or _s(cfg.get("sha8"))
    git = _s(bi.get("project_git")) or _s(cfg.get("git")) or _s(cfg.get("project_git"))
    built_at = _s(bi.get("built_at")) or _s(cfg.get("built_at"))
    host = _s(bi.get("host")) or _s(cfg.get("host"))

    fam = linux_family_key(
        project=project or None,
        platform=platform or None,
        defconfig_short_name=short or None,
        config_sha256=sha or None,
    )
    build = linux_build_key(fam, project_git=git or None, built_at=built_at or None, host=host or None)
    label = linux_family_label(
        project=project or None,
        defconfig_short_name=short or None,
        board_id=board_id,
        os_kind=os_kind,
    )
    return {
        "os_kind": os_kind,
        "fw_family_key": fam,
        "fw_family_label": label,
        "fw_build_key": build,
        "fw_build_id": git or None,
        "fw_built_at": built_at or None,
        "project": project or None,
        "platform": platform or None,
        "defconfig_short": short or None,
        "config_sha256": sha or None,
        "project_git": git or None,
        "host": host or None,
        "build_config": {
            "project": project or None,
            "platform": platform or None,
            "defconfig_short": short or None,
            "config_sha256": sha or None,
            "project_git": git or None,
            "built_at": built_at or None,
            "host": host or None,
            "gz_filename": gz or None,
        },
    }


def identity_from_android_props(
    props: Mapping[str, Any], *, from_fallback: bool = False
) -> dict:
    brand = _s(props.get("brand") or props.get("ro.product.brand"))
    device = _s(props.get("device") or props.get("ro.product.device"))
    if not device:
        fp = _s(props.get("fingerprint") or props.get("ro.build.fingerprint"))
        # brand/product/device:release/...
        parts = fp.split("/")
        if len(parts) >= 3:
            device = parts[2].split(":", 1)[0]
            if not brand:
                brand = parts[0]
    name = _s(props.get("name") or props.get("ro.product.name"))
    model = _s(props.get("model") or props.get("ro.product.model"))
    platform = _s(props.get("board_platform") or props.get("ro.board.platform"))
    build_type = _s(props.get("build_type") or props.get("ro.build.type"))
    build_tags = _s(props.get("build_tags") or props.get("ro.build.tags"))
    build_id = _s(props.get("build_id") or props.get("ro.build.id"))
    incremental = _s(
        props.get("incremental") or props.get("ro.build.version.incremental")
    )
    date_utc = _s(props.get("date_utc") or props.get("ro.build.date.utc"))
    release = _s(props.get("release") or props.get("ro.build.version.release"))
    sdk = _s(props.get("sdk") or props.get("ro.build.version.sdk"))
    display = _s(props.get("display_id") or props.get("ro.build.display.id"))
    fingerprint = _s(props.get("fingerprint") or props.get("ro.build.fingerprint"))

    fam = android_family_key(
        brand=brand or None,
        product_device=device or None,
        board_platform=platform or None,
        build_type=build_type or None,
    )
    build = android_build_key(
        fam,
        build_id=build_id or None,
        incremental=incremental or None,
        date_utc=date_utc or None,
    )
    label = android_family_label(
        brand=brand or None,
        product_device=device or None,
        from_fallback=from_fallback,
    )
    return {
        "os_kind": "android",
        "family_from_fallback": bool(from_fallback),
        "fw_family_key": fam,
        "fw_family_label": label,
        "fw_build_key": build,
        "fw_build_id": fingerprint or build_id or None,
        "fw_built_at": date_utc or None,
        "product_brand": brand or None,
        "product_name": name or None,
        "product_device": device or None,
        "product_model": model or None,
        "board_platform": platform or None,
        "os_version": display or release or None,
        "os_sdk": sdk or None,
        "android_version": release or None,
        "build_config": {
            "brand": brand or None,
            "device": device or None,
            "platform": platform or None,
            "build_type": build_type or None,
            "build_tags": build_tags or None,
            "build_id": build_id or None,
            "incremental": incremental or None,
            "date_utc": date_utc or None,
        },
    }


def _device_attr(d: Any, name: str, default: Any = None) -> Any:
    if isinstance(d, Mapping):
        return d.get(name, default)
    return getattr(d, name, default)


def group_families(devices: Iterable[Any]) -> list[dict]:
    """按 fw_family_key 聚合：label、os_kind、台数、版本直方图、最近上报、verdict 分布。"""
    buckets: dict[str, dict] = {}
    for d in devices:
        key = _s(_device_attr(d, "fw_family_key")) or "unknown"
        label = _s(_device_attr(d, "fw_family_label")) or "待识别"
        kind = _s(_device_attr(d, "os_kind")) or "unknown"
        ver = _s(_device_attr(d, "os_version") or _device_attr(d, "firmware_version"))
        last = _device_attr(d, "last_seen_at") or _device_attr(d, "last_probe_at")
        verdict = None
        cfg = _device_attr(d, "config")
        if isinstance(cfg, Mapping):
            verdict = cfg.get("verdict")
        elif _device_attr(d, "binding_verdict"):
            verdict = _device_attr(d, "binding_verdict")

        b = buckets.get(key)
        if b is None:
            b = {
                "fw_family_key": key,
                "fw_family_label": label,
                "os_kind": kind,
                "device_count": 0,
                "version_histogram": Counter(),
                "last_seen_at": None,
                "verdict_counts": Counter(),
            }
            buckets[key] = b
        b["device_count"] += 1
        # 按版本字符串原样分组；空版本记「未采集」，不做跨命名合并
        b["version_histogram"][ver if ver else "未采集"] += 1
        if verdict:
            b["verdict_counts"][str(verdict)] += 1
        if last is not None:
            prev = b["last_seen_at"]
            try:
                if prev is None or last > prev:
                    b["last_seen_at"] = last
            except TypeError:
                b["last_seen_at"] = last

    out: list[dict] = []
    for b in buckets.values():
        # 同 family 内版本按串排序（仅展示；不跨 family 比较）
        hist = [
            {"version": v, "count": n}
            for v, n in sorted(b["version_histogram"].items(), key=lambda x: x[0])
        ]
        last = b["last_seen_at"]
        if hasattr(last, "isoformat"):
            last = last.isoformat()
        out.append(
            {
                "fw_family_key": b["fw_family_key"],
                "fw_family_label": b["fw_family_label"],
                "os_kind": b["os_kind"],
                "device_count": b["device_count"],
                "version_histogram": hist,
                "last_seen_at": last,
                "verdict_counts": dict(b["verdict_counts"]),
            }
        )
    out.sort(key=lambda r: (-r["device_count"], r["fw_family_label"]))
    return out


def flag_shared_version(devices: Iterable[Any]) -> list[dict]:
    """同 os_version 跨 family → 黄标「版本串相同但品类不同」。

    返回 ``[{os_version, families:[{key,label}], device_ids:[...], flag}]``。
    """
    by_ver: dict[str, list[Any]] = defaultdict(list)
    for d in devices:
        ver = _s(_device_attr(d, "os_version"))
        if not ver:
            continue
        # 前缀可比：QM10XD/nxf7e 整串只差时间戳；用「去时间戳前缀」再比一次
        by_ver[ver].append(d)
        prefix = _version_prefix(ver)
        if prefix and prefix != ver:
            by_ver[prefix].append(d)

    seen_pairs: set[tuple[str, str]] = set()
    flags: list[dict] = []
    for ver, rows in by_ver.items():
        fams: dict[str, str] = {}
        ids: list[str] = []
        for d in rows:
            key = _s(_device_attr(d, "fw_family_key")) or "unknown"
            label = _s(_device_attr(d, "fw_family_label")) or key
            fams[key] = label
            did = _s(_device_attr(d, "device_id"))
            if did and did not in ids:
                ids.append(did)
        if len(fams) <= 1:
            continue
        fam_keys = tuple(sorted(fams.keys()))
        # 去重：同一对 family 只报一次（优先完整版本串条目）
        pair_id = (ver, "|".join(fam_keys))
        if pair_id in seen_pairs:
            continue
        # 若 ver 是前缀，且已有完整串覆盖相同 families，跳过前缀重复
        skip = False
        for prev_ver, prev_fams in seen_pairs:
            if prev_fams == "|".join(fam_keys) and (
                prev_ver.startswith(ver) or ver.startswith(prev_ver)
            ):
                skip = True
                break
        if skip:
            continue
        seen_pairs.add(pair_id)
        flags.append(
            {
                "os_version": ver,
                "families": [
                    {"fw_family_key": k, "fw_family_label": fams[k]} for k in sorted(fams)
                ],
                "device_ids": ids,
                "flag": "shared_version_cross_family",
                "message": "版本串相同但品类不同",
            }
        )
    return flags


def _version_prefix(ver: str) -> str | None:
    """DB_V1.0.0-default_4959b4e-unknown_unknown_20261211_094544 → 去尾部时间戳。"""
    m = re.match(
        r"^(DB_[^-]+-[^-]+-[^_]+(?:_[^_]+)?)_\d{8}_\d{6}$",
        ver,
    )
    if m:
        return m.group(1)
    # 更宽松：去掉末尾 _YYYYMMDD_HHMMSS
    m2 = re.match(r"^(.+)_\d{8}_\d{6}$", ver)
    return m2.group(1) if m2 else None


def shared_version_set(devices: Iterable[Any]) -> set[str]:
    """返回带跨 family 黄标的 device_id 集合（供列表渲染）。"""
    flagged: set[str] = set()
    for item in flag_shared_version(devices):
        flagged.update(item.get("device_ids") or [])
    return flagged
