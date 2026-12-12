"""固件基线（v1.2.15）。

XOS（linux_xos）：从 Daily/XOS/ 自动抓取各项目最新构建序号；
Android / NUTTX：靠人工在 product_type 上标注标准固件。

判定只给可解析的事实态，禁止猜测：解析不出 → unparsable / no_baseline。
"""
from __future__ import annotations

import json
import logging
import re
import urllib.request
from typing import Any
from urllib.parse import unquote

from sqlalchemy.orm import Session

from app.models import Device, FirmwareBaseline, ProductType
from app.utils import utcnow

logger = logging.getLogger(__name__)

SCOPE_XOS_PROJECT = "xos_project"
SCOPE_PRODUCT_TYPE = "product_type"
SOURCE_DAILY_XOS = "daily_xos"
SOURCE_MANUAL = "manual"

# Daily 项目名 → 库内 family project（仅非 1:1；同名直接命中，不进本表）
DAILY_TO_FAMILY: dict[str, str] = {
    "qm10xv_evb": "qm10xv_full",
    "nxf7": "nxf7e",
    "IPC": "北觅 IPC",
}
FAMILY_TO_DAILY: dict[str, str] = {v: k for k, v in DAILY_TO_FAMILY.items()}

_LISTING_RE = re.compile(
    r'<a href="([^"/]+)/">[^<]*</a>\s*'
    r"(\d{2}-[A-Za-z]{3}-\d{4} \d{2}:\d{2})?"
)
_TAR_RE = re.compile(
    r'href="(CURRENT-build_([^"/]+)\.tar\.gz)"',
    re.IGNORECASE,
)
_SEQ_FROM_VERSION_RE = re.compile(r"(\d+)\s*$")
_DIGIT_DIR_RE = re.compile(r"^\d+$")

DEFAULT_KEEP_BUILDS = 10


def _ensure_slash(url: str) -> str:
    return url if url.endswith("/") else url + "/"


def _http_get(url: str, timeout: float | int = 8) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "quamm-tres/1.2.15"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", "replace")


def _parse_listing_dirs(html: str) -> list[tuple[str, str]]:
    """Apache 目录列表 → [(name, mtime_str), ...]。"""
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for name, mtime in _LISTING_RE.findall(html or ""):
        name = unquote(name).strip()
        if not name or name in (".", "..") or name in seen:
            continue
        seen.add(name)
        out.append((name, mtime or ""))
    return out


def list_daily_projects(base: str, *, timeout: float | int = 8) -> dict[str, str]:
    """解析 Daily/XOS/ 首页 → ``{project_name: mtime}``。"""
    url = _ensure_slash(base)
    html = _http_get(url, timeout=timeout)
    return {name: mtime for name, mtime in _parse_listing_dirs(html)}


def latest_build(
    base: str,
    project: str,
    *,
    timeout: float | int = 8,
    keep: int = DEFAULT_KEEP_BUILDS,
) -> dict[str, Any] | None:
    """取项目下最大数字目录中的 CURRENT-build_<tag>.tar.gz。

    返回 ``{seq, tag, built_at, url}``；无数字目录或无 tar → None。
    只保留最近 ``keep`` 个序号目录参与选取（取其中最大）。
    """
    proj_url = _ensure_slash(_ensure_slash(base) + project.strip().strip("/"))
    html = _http_get(proj_url, timeout=timeout)
    seqs: list[tuple[int, str]] = []
    for name, mtime in _parse_listing_dirs(html):
        if not _DIGIT_DIR_RE.match(name):
            continue
        seqs.append((int(name), mtime))
    if not seqs:
        return None
    seqs.sort(key=lambda x: x[0], reverse=True)
    seqs = seqs[: max(1, int(keep))]
    # 从最大序号往下找第一个带 CURRENT-build_*.tar.gz 的目录（最新空目录不算基线）
    for seq, dir_mtime in seqs:
        build_url = _ensure_slash(f"{proj_url}{seq}")
        try:
            build_html = _http_get(build_url, timeout=timeout)
        except Exception:  # noqa: BLE001
            continue
        m = _TAR_RE.search(build_html or "")
        if not m:
            continue
        tar_name, tag = m.group(1), m.group(2)
        built_at = dir_mtime
        file_mtime_re = re.compile(
            r'href="' + re.escape(tar_name) + r'"[^<]*</a>\s*'
            r"(\d{2}-[A-Za-z]{3}-\d{4} \d{2}:\d{2})?"
        )
        fm = file_mtime_re.search(build_html or "")
        if fm and fm.group(1):
            built_at = fm.group(1)
        return {
            "seq": seq,
            "tag": tag,
            "built_at": built_at or None,
            "url": build_url,
            "tar_name": tar_name,
        }
    return None


def _family_project_token(label_or_project: str | None) -> str | None:
    raw = (label_or_project or "").strip()
    if not raw:
        return None
    if "·" in raw:
        raw = raw.split("·", 1)[1].strip()
    # 去掉板号后缀 -V03
    m = re.match(r"^(.*?)-(v\d+)$", raw, re.I)
    if m:
        raw = m.group(1)
    return raw or None


def collect_family_projects(session: Session) -> set[str]:
    """从设备 / 机型收集 XOS family project 名。"""
    found: set[str] = set()
    for (label,) in (
        session.query(Device.fw_family_label)
        .filter(Device.fw_family_label.isnot(None))
        .all()
    ):
        tok = _family_project_token(label)
        if tok:
            # liteIPC-nor4m → 也登记根 project liteIPC？不猜；只取整段与首段
            found.add(tok)
            if "-" in tok or "_" in tok:
                # 保留完整 token；首段仅作辅助匹配（exact Daily 名）
                head = re.split(r"[-_]", tok, 1)[0]
                if head:
                    found.add(head)
    for (proj,) in (
        session.query(Device.project_name)
        .filter(Device.project_name.isnot(None))
        .all()
    ):
        p = (proj or "").strip()
        if p:
            found.add(p)
    for d in session.query(Device).filter(Device.eng_config.isnot(None)).all():
        try:
            eng = json.loads(d.eng_config or "")
        except (ValueError, TypeError):
            continue
        if not isinstance(eng, dict):
            continue
        bi = eng.get("build_info") or {}
        p = (bi.get("project") or "").strip()
        if p:
            found.add(p)
    for (label,) in (
        session.query(ProductType.fw_family_label)
        .filter(ProductType.fw_family_label.isnot(None))
        .all()
    ):
        tok = _family_project_token(label)
        if tok:
            found.add(tok)
    return found


def families_for_daily_project(daily_name: str, family_projects: set[str]) -> list[str]:
    """Daily 项目命中的 family 列表（别名或同名）。"""
    hits: list[str] = []
    alias_fam = DAILY_TO_FAMILY.get(daily_name)
    if alias_fam and alias_fam in family_projects:
        hits.append(alias_fam)
    if daily_name in family_projects:
        if daily_name not in hits:
            hits.append(daily_name)
    # 也匹配以 daily_name 为前缀的 family（liteIPC vs liteIPC-nor4m）——禁止模糊；
    # 仅当 family 集合中有完全相等的 token。
    return hits


def daily_key_for_family_project(family_project: str) -> str | None:
    """family project → Daily scope_key；无映射返回 None（不猜）。"""
    fp = (family_project or "").strip()
    if not fp:
        return None
    if fp in FAMILY_TO_DAILY:
        return FAMILY_TO_DAILY[fp]
    # 同名即 Daily 目录名
    return fp


def _upsert_xos_row(
    session: Session,
    *,
    project: str,
    build: dict[str, Any],
    updated_by: str | None,
) -> FirmwareBaseline:
    row = (
        session.query(FirmwareBaseline)
        .filter(
            FirmwareBaseline.scope == SCOPE_XOS_PROJECT,
            FirmwareBaseline.scope_key == project,
        )
        .first()
    )
    now = utcnow()
    if row is None:
        row = FirmwareBaseline(
            scope=SCOPE_XOS_PROJECT,
            scope_key=project,
            baseline_tag=build["tag"],
            baseline_seq=int(build["seq"]),
            baseline_built_at=build.get("built_at"),
            source=SOURCE_DAILY_XOS,
            source_url=build.get("url"),
            enabled=True,
            note=None,
            updated_at=now,
            updated_by=updated_by,
        )
        session.add(row)
    else:
        row.baseline_tag = build["tag"]
        row.baseline_seq = int(build["seq"])
        row.baseline_built_at = build.get("built_at")
        row.source = SOURCE_DAILY_XOS
        row.source_url = build.get("url")
        row.updated_at = now
        row.updated_by = updated_by
    return row


def refresh_xos_baselines(
    session: Session,
    base: str,
    only_projects: list[str] | None = None,
    *,
    timeout: float | int = 8,
    updated_by: str | None = "system",
) -> dict[str, Any]:
    """抓取 Daily 并 upsert 基线。

    返回 ``{updated, unmatched_projects, failed, families_matched}``。
    单个项目失败只记入 failed，不中断。
    """
    base = _ensure_slash(base)
    try:
        projects = list_daily_projects(base, timeout=timeout)
    except Exception as e:  # noqa: BLE001
        return {
            "updated": [],
            "unmatched_projects": [],
            "failed": [{"project": "*", "error": str(e)}],
            "families_matched": {},
        }

    family_projects = collect_family_projects(session)
    allow = None
    if only_projects:
        allow = {p.strip() for p in only_projects if p and str(p).strip()}

    updated: list[dict[str, Any]] = []
    unmatched: list[str] = []
    failed: list[dict[str, str]] = []
    families_matched: dict[str, list[str]] = {}

    for name in sorted(projects.keys()):
        if allow is not None and name not in allow:
            continue
        fams = families_for_daily_project(name, family_projects)
        if not fams:
            unmatched.append(name)
        try:
            build = latest_build(base, name, timeout=timeout)
            if build is None:
                failed.append({"project": name, "error": "no_build_tar"})
                continue
            _upsert_xos_row(
                session, project=name, build=build, updated_by=updated_by
            )
            updated.append(
                {
                    "project": name,
                    "tag": build["tag"],
                    "seq": build["seq"],
                    "built_at": build.get("built_at"),
                    "url": build.get("url"),
                    "families": fams,
                }
            )
            if fams:
                families_matched[name] = fams
        except Exception as e:  # noqa: BLE001
            logger.warning("baseline refresh failed for %s: %s", name, e)
            failed.append({"project": name, "error": str(e)})

    session.commit()
    return {
        "updated": updated,
        "unmatched_projects": unmatched,
        "failed": failed,
        "families_matched": families_matched,
    }


def load_baseline_index(session: Session) -> dict[tuple[str, str], FirmwareBaseline]:
    """一次查出全部启用基线，供列表避免 N+1。"""
    rows = (
        session.query(FirmwareBaseline)
        .filter(FirmwareBaseline.enabled.is_(True))
        .all()
    )
    return {(r.scope, r.scope_key): r for r in rows}


def _device_family_project(device: Device) -> str | None:
    eng_raw = getattr(device, "eng_config", None)
    if eng_raw:
        try:
            eng = json.loads(eng_raw)
            if isinstance(eng, dict):
                bi = eng.get("build_info") or {}
                p = (bi.get("project") or "").strip()
                if p:
                    return p
        except (ValueError, TypeError):
            pass
    if device.project_name:
        return device.project_name.strip()
    return _family_project_token(getattr(device, "fw_family_label", None))


def resolve_baseline(
    session: Session,
    device: Device,
    *,
    index: dict[tuple[str, str], FirmwareBaseline] | None = None,
) -> FirmwareBaseline | None:
    """按 os_kind 解析设备基线；无则 None。"""
    os_kind = (getattr(device, "os_kind", None) or "").strip()

    def _get(scope: str, key: str) -> FirmwareBaseline | None:
        if not key:
            return None
        if index is not None:
            return index.get((scope, key))
        return (
            session.query(FirmwareBaseline)
            .filter(
                FirmwareBaseline.scope == scope,
                FirmwareBaseline.scope_key == key,
                FirmwareBaseline.enabled.is_(True),
            )
            .first()
        )

    if os_kind in ("linux_xos", "linux", ""):
        # 未识别但有 XOS 指纹时也尝试 project 基线
        if os_kind == "linux":
            pass  # linux 非 XOS：仍可试 project，但通常无 Daily
        fam_proj = _device_family_project(device)
        if fam_proj:
            daily = daily_key_for_family_project(fam_proj)
            if daily:
                row = _get(SCOPE_XOS_PROJECT, daily)
                if row is not None:
                    return row
            # 别名表未命中且同名也不在基线表 → None（不模糊）
        if os_kind == "linux_xos" or os_kind == "":
            return None

    if os_kind == "android" or os_kind == "nuttx":
        mc = (device.model_class or "").strip()
        return _get(SCOPE_PRODUCT_TYPE, mc) if mc else None

    return None


def extract_xos_seq(device: Device) -> int | None:
    """从 os_version / fw_build_id 末尾提取构建序号；解析不出 → None。"""
    for raw in (
        getattr(device, "os_version", None),
        getattr(device, "fw_build_id", None),
        getattr(device, "firmware_version", None),
    ):
        s = (raw or "").strip()
        if not s:
            continue
        m = _SEQ_FROM_VERSION_RE.search(s)
        if m:
            try:
                return int(m.group(1))
            except ValueError:
                continue
    return None


def _norm_ver(s: str | None) -> str:
    return re.sub(r"\s+", "", (s or "").strip().lower())


def _android_candidates(device: Device) -> list[str]:
    out: list[str] = []
    for v in (device.os_version, getattr(device, "firmware_version", None)):
        if v and str(v).strip():
            out.append(str(v).strip())
    raw = getattr(device, "build_config", None)
    if raw:
        try:
            bc = json.loads(raw)
        except (ValueError, TypeError):
            bc = {}
        if isinstance(bc, dict):
            for k in ("build_id", "incremental"):
                v = bc.get(k)
                if v and str(v).strip():
                    out.append(str(v).strip())
    return out


def judge(device: Device, baseline: FirmwareBaseline | None) -> dict[str, Any]:
    """返回 ``{verdict, delta, baseline_tag, reason}``。

    verdict:
      - XOS: latest / behind / ahead / unparsable / no_baseline
      - Android: match / drift / no_baseline
      - NUTTX: match / drift / no_baseline
    """
    if baseline is None or not getattr(baseline, "enabled", True):
        return {
            "verdict": "no_baseline",
            "delta": None,
            "baseline_tag": None,
            "reason": "no_baseline",
        }

    tag = baseline.baseline_tag
    os_kind = (getattr(device, "os_kind", None) or "").strip()

    if baseline.scope == SCOPE_XOS_PROJECT or os_kind in ("linux_xos", "linux", ""):
        if baseline.scope == SCOPE_XOS_PROJECT:
            seq = extract_xos_seq(device)
            if seq is None:
                return {
                    "verdict": "unparsable",
                    "delta": None,
                    "baseline_tag": tag,
                    "reason": "cannot_parse_device_seq",
                }
            base_seq = baseline.baseline_seq
            if base_seq is None:
                return {
                    "verdict": "unparsable",
                    "delta": None,
                    "baseline_tag": tag,
                    "reason": "baseline_seq_missing",
                }
            if seq == base_seq:
                return {
                    "verdict": "latest",
                    "delta": 0,
                    "baseline_tag": tag,
                    "reason": "seq_equal",
                }
            if seq < base_seq:
                return {
                    "verdict": "behind",
                    "delta": base_seq - seq,
                    "baseline_tag": tag,
                    "reason": "seq_behind",
                }
            return {
                "verdict": "ahead",
                "delta": seq - base_seq,
                "baseline_tag": tag,
                "reason": "seq_ahead",
            }

    if os_kind == "android" or baseline.scope == SCOPE_PRODUCT_TYPE and os_kind == "android":
        cands = _android_candidates(device)
        if not cands:
            return {
                "verdict": "unparsable",
                "delta": None,
                "baseline_tag": tag,
                "reason": "no_android_version_fields",
            }
        nt = _norm_ver(tag)
        if any(_norm_ver(c) == nt for c in cands):
            return {
                "verdict": "match",
                "delta": 0,
                "baseline_tag": tag,
                "reason": "android_field_hit",
            }
        return {
            "verdict": "drift",
            "delta": None,
            "baseline_tag": tag,
            "reason": "android_no_hit",
        }

    if os_kind == "nuttx":
        fw = _norm_ver(getattr(device, "firmware_version", None))
        if not fw:
            return {
                "verdict": "unparsable",
                "delta": None,
                "baseline_tag": tag,
                "reason": "no_firmware_version",
            }
        if fw == _norm_ver(tag):
            return {
                "verdict": "match",
                "delta": 0,
                "baseline_tag": tag,
                "reason": "nuttx_equal",
            }
        return {
            "verdict": "drift",
            "delta": None,
            "baseline_tag": tag,
            "reason": "nuttx_mismatch",
        }

    return {
        "verdict": "no_baseline",
        "delta": None,
        "baseline_tag": tag,
        "reason": "os_kind_unsupported",
    }


def upsert_manual_baseline(
    session: Session,
    *,
    product_type: str,
    baseline_tag: str,
    note: str | None = None,
    enabled: bool = True,
    updated_by: str | None = None,
) -> FirmwareBaseline:
    pt = (product_type or "").strip()
    tag = (baseline_tag or "").strip()
    if not pt or not tag:
        raise ValueError("product_type and baseline_tag required")
    row = (
        session.query(FirmwareBaseline)
        .filter(
            FirmwareBaseline.scope == SCOPE_PRODUCT_TYPE,
            FirmwareBaseline.scope_key == pt,
        )
        .first()
    )
    now = utcnow()
    if row is None:
        row = FirmwareBaseline(
            scope=SCOPE_PRODUCT_TYPE,
            scope_key=pt,
            baseline_tag=tag,
            baseline_seq=None,
            baseline_built_at=now.strftime("%Y-%m-%d %H:%M"),
            source=SOURCE_MANUAL,
            source_url=None,
            enabled=bool(enabled),
            note=note,
            updated_at=now,
            updated_by=updated_by,
        )
        session.add(row)
    else:
        row.baseline_tag = tag
        row.baseline_seq = None
        row.baseline_built_at = now.strftime("%Y-%m-%d %H:%M")
        row.source = SOURCE_MANUAL
        row.enabled = bool(enabled)
        if note is not None:
            row.note = note
        row.updated_at = now
        row.updated_by = updated_by
    session.commit()
    session.refresh(row)
    return row


def list_baselines_view(session: Session) -> list[dict[str, Any]]:
    """基线列表 + device 计数 + 匹配 family。"""
    rows = session.query(FirmwareBaseline).order_by(
        FirmwareBaseline.scope, FirmwareBaseline.scope_key
    ).all()
    family_projects = collect_family_projects(session)

    # device 计数：按 resolve 规则粗算
    devices = (
        session.query(Device)
        .filter(Device.status.notin_(["retired", "ignored"]))
        .all()
    )
    index = {(r.scope, r.scope_key): r for r in rows if r.enabled}
    counts: dict[int, int] = {r.id: 0 for r in rows}
    for d in devices:
        bl = resolve_baseline(session, d, index=index)
        if bl is not None and bl.id in counts:
            counts[bl.id] += 1

    out: list[dict[str, Any]] = []
    for r in rows:
        fams: list[str] = []
        if r.scope == SCOPE_XOS_PROJECT:
            fams = families_for_daily_project(r.scope_key, family_projects)
        out.append(
            {
                "id": r.id,
                "scope": r.scope,
                "scope_key": r.scope_key,
                "baseline_tag": r.baseline_tag,
                "baseline_seq": r.baseline_seq,
                "baseline_built_at": r.baseline_built_at,
                "source": r.source,
                "source_url": r.source_url,
                "enabled": bool(r.enabled),
                "note": r.note,
                "updated_at": r.updated_at.isoformat() if r.updated_at else None,
                "updated_by": r.updated_by,
                "device_count": counts.get(r.id, 0),
                "families": fams,
            }
        )
    return out


def default_daily_base() -> str:
    """优先 RES_BASELINE_XOS_DAILY_URL，否则回退 db_source daily 根。"""
    import os

    from app.config import settings

    env = (os.environ.get("RES_BASELINE_XOS_DAILY_URL") or "").strip()
    if env:
        return _ensure_slash(env)
    cfg = (getattr(settings, "baseline_xos_daily_url", None) or "").strip()
    if cfg:
        return _ensure_slash(cfg)
    try:
        from app import db_source

        sources = db_source.get_sources()
        daily = (sources.get("daily") or "").strip()
        if daily:
            return _ensure_slash(daily)
    except Exception:  # noqa: BLE001
        pass
    return ""
