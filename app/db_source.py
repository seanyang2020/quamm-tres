"""DB 构建源（吸纳 dbxostest.py 的核心逻辑，库式实现，经 MCP 释放）。

能力：
- 智能适配提供的 DB 目录：支持源别名（daily/release）、完整 URL、局域网地址、相对工程路径；
- 探测 DB 目录是否可用（HTTP 可达、目录类型：源根/工程/版本）；
- 枚举工程、发现整数 DB 版本（latest/ 目录、HTML 解析、二分兜底稀疏版本）；
- 版本目录特征词提炼、按 feature 关键字（AND）过滤版本/包名；
- 列出/下载 CURRENT*.gz 包（同版本多包时优先 debug，否则最大包，对齐 dbxostest）；
- 解压并定位 qmimages/script.ini；
- 读取设备当前 DB 版本（优先 /.DB_* marker；无命中时兜底 /system/version、/etc/version）；
- 经 xosadb2update 执行 DB 版本升级。

只依赖标准库 + 系统 adb/xosadb2update，不引入 CLI/邮件/HTML 报告等外围逻辑。
"""
from __future__ import annotations

import glob
import json
import logging
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import time
import tomllib
import urllib.error
import urllib.request
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlparse

from app.domain.catalog import DomainError
from app.utils import utcnow

logger = logging.getLogger(__name__)

MAX_VERSION = 2000
_HREF_RE = re.compile(r'href="([^"]+)"')
_IPV4_RE = re.compile(r"^(\d{1,3}(?:\.\d{1,3}){3})([/\\].*)?$")
_DATE_TOKEN_RE = re.compile(r"^(?:\d{8}|\d{4}-\d{2}-\d{2})$")
_FEATURE_SPLIT_RE = re.compile(r"[_\-\.\s/]+")
# Apache 列表行里偶发的字节大小（用于无 debug 时选最大包）
_SIZE_RE = re.compile(
    r'href="([^"]+\.tar\.gz)"[^<]*</a>\s+\S+\s+\S+\s+(\d+)',
    re.IGNORECASE,
)

# ---------------- DB 源配置（地址只来自配置，代码层只有非地址默认值） ----------------

_HTTP_SCHEME = "http://"  # config-literal: URL scheme 前缀，非固定地址
_DB_SOURCES_HINT = (
    "请设置 RES_DB_SOURCES（形如 daily=<地址>;release=<地址>），"
    "或 RES_DB_SOURCES_FILE 指向 TOML（默认 /etc/quamm-tres/db_sources.toml），"
    "或旧变量 RES_XOS_BASE_URL。"
)
# 进程内缓存：环境变量/启动参数变更须重启；配置文件按 TTL 重读。
# 测试或显式 reload 时调用 clear_sources_cache() 立即失效。
_sources_cache: dict = {"expires": 0.0, "sources": {}, "base": ""}


def is_http_url(value: str) -> bool:
    """是否为带主机的 http(s) URL（可安全拼接子路径）。"""
    parsed = urlparse(str(value or ""))
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def _env_or_setting(env_key: str, attr: str) -> str:
    """环境变量优先于 Settings（Settings 在进程启动时载入）。"""
    from app.config import settings

    value = os.environ.get(env_key)
    if value is None or not str(value).strip():
        value = getattr(settings, attr, "")
    return str(value or "").strip()


def _ensure_trailing_slash(url: str) -> str:
    return url if url.endswith("/") else url + "/"


def _parse_env_sources(raw: str) -> dict[str, str]:
    """解析 RES_DB_SOURCES：daily=<地址>;release=<地址>。"""
    out: dict[str, str] = {}
    for chunk in raw.split(";"):
        chunk = chunk.strip()
        if not chunk:
            continue
        if "=" not in chunk:
            raise DomainError(
                "DB_SOURCES_CONFIG_INVALID",
                "RES_DB_SOURCES 格式错误，应为 alias=<地址>;alias=<地址>",
                {"field": "RES_DB_SOURCES"},
            )
        alias, url = (part.strip() for part in chunk.split("=", 1))
        if not alias or not is_http_url(url):
            raise DomainError(
                "DB_SOURCES_CONFIG_INVALID",
                f"RES_DB_SOURCES 别名/地址非法：{alias or chunk}",
                {"field": "RES_DB_SOURCES", "alias": alias},
            )
        if alias in out:
            raise DomainError(
                "DB_SOURCES_CONFIG_INVALID",
                f"RES_DB_SOURCES 别名重复：{alias}",
                {"field": "RES_DB_SOURCES", "alias": alias},
            )
        out[alias] = _ensure_trailing_slash(url)
    if not out:
        raise DomainError(
            "DB_SOURCES_CONFIG_INVALID",
            "RES_DB_SOURCES 为空",
            {"field": "RES_DB_SOURCES"},
        )
    return out


def _load_toml_sources(path: Path) -> tuple[dict[str, str], str]:
    """读取 TOML 配置，返回 (sources, base)；文件不存在视为未配置。"""
    try:
        with path.open("rb") as fp:
            data = tomllib.load(fp)
    except FileNotFoundError:
        return {}, ""
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise DomainError(
            "DB_SOURCES_CONFIG_INVALID",
            f"RES_DB_SOURCES_FILE 解析失败（{path}）：{exc}",
            {"field": "RES_DB_SOURCES_FILE", "path": str(path)},
        )
    if not isinstance(data, dict):
        raise DomainError(
            "DB_SOURCES_CONFIG_INVALID",
            "RES_DB_SOURCES_FILE 顶层必须是 table",
            {"field": "RES_DB_SOURCES_FILE"},
        )
    base = str(data.get("base") or "").strip()
    raw_sources = data.get("sources") or {}
    if not isinstance(raw_sources, dict):
        raise DomainError(
            "DB_SOURCES_CONFIG_INVALID",
            "RES_DB_SOURCES_FILE 的 [sources] 必须是 table",
            {"field": "RES_DB_SOURCES_FILE.sources"},
        )
    sources: dict[str, str] = {}
    for alias, url in raw_sources.items():
        name = str(alias).strip()
        if not name or not is_http_url(str(url)):
            raise DomainError(
                "DB_SOURCES_CONFIG_INVALID",
                f"RES_DB_SOURCES_FILE 别名/地址非法：{name}",
                {"field": "RES_DB_SOURCES_FILE.sources", "alias": name},
            )
        sources[name] = _ensure_trailing_slash(str(url).strip())
    return sources, base


def _first_base(sources: dict[str, str]) -> str:
    alias = "daily" if "daily" in sources else sorted(sources)[0]
    return sources[alias].rstrip("/")


def _resolve_sources() -> tuple[dict[str, str], str]:
    """固定优先级：RES_DB_SOURCES > TOML > RES_XOS_BASE_URL > 无默认地址。"""
    env_raw = _env_or_setting("RES_DB_SOURCES", "db_sources")
    if env_raw:
        sources = _parse_env_sources(env_raw)
        return sources, _first_base(sources)

    file_raw = _env_or_setting("RES_DB_SOURCES_FILE", "db_sources_file")
    if file_raw:
        sources, base = _load_toml_sources(Path(file_raw))
        if sources:
            return sources, base.rstrip("/") or _first_base(sources)

    old = _env_or_setting("RES_XOS_BASE_URL", "xos_base_url")
    if old:
        if not is_http_url(old):
            raise DomainError(
                "DB_SOURCES_CONFIG_INVALID",
                "RES_XOS_BASE_URL 必须是 http(s) 地址",
                {"field": "RES_XOS_BASE_URL"},
            )
        return {"daily": _ensure_trailing_slash(old)}, old.rstrip("/")

    return {}, ""


def _cached_sources() -> dict:
    ttl = 60
    try:
        from app.config import settings

        ttl = max(0, int(settings.db_resolve_cache_ttl_s))
    except Exception:
        pass
    now = time.monotonic()
    if now < float(_sources_cache["expires"]):
        return _sources_cache
    sources, base = _resolve_sources()
    _sources_cache.update(sources=sources, base=base, expires=now + ttl)
    return _sources_cache


def clear_sources_cache() -> None:
    """配置变更后手动失效（进程重启也会自然重建）。"""
    _sources_cache.update(expires=0.0, sources={}, base="")


def get_sources() -> dict[str, str]:
    """返回 {别名: 源根 URL}。进程内缓存；配置变更需重启（或 clear_sources_cache）。"""
    return dict(_cached_sources()["sources"])


def is_source_alias(name: str | None) -> bool:
    """是否为已配置的源别名（配置缺失/损坏时返回 False，不抛异常）。"""
    raw = (name or "").strip()
    if not raw:
        return False
    try:
        return raw in get_sources()
    except DomainError:
        return False


def get_sources_info() -> dict:
    """/api/health 用：只回别名/是否配置/base；配置损坏也不让 health 500。"""
    try:
        cached = _cached_sources()
    except DomainError as exc:
        return {"configured": False, "aliases": [], "base": "", "error": exc.code}
    return {
        "configured": bool(cached["sources"]),
        "aliases": sorted(cached["sources"]),
        "base": cached["base"],
    }


def validate_sources_config() -> dict:
    """启动校验：配置非法直接报字段名；未配置不算错误（启动不崩）。"""
    sources, base = _resolve_sources()
    return {"configured": bool(sources), "aliases": sorted(sources), "base": base}


def require_sources() -> dict[str, str]:
    """所有 DB 源操作入口：未配置即 DB_ROOT_NOT_CONFIGURED（带配置提示）。"""
    sources = get_sources()
    if not sources:
        raise DomainError(
            "DB_ROOT_NOT_CONFIGURED",
            "DB 源未配置。" + _DB_SOURCES_HINT,
            {"hint": _DB_SOURCES_HINT, "configured": False},
        )
    return sources


def _default_alias(sources: dict[str, str] | None = None) -> str:
    sources = sources if sources is not None else get_sources()
    return "daily" if "daily" in sources else sorted(sources)[0]


def _http_timeout(timeout: int | float | None = None) -> float:
    if timeout is not None:
        return float(timeout)
    from app.config import settings

    return float(settings.db_http_timeout_s)


def _max_candidates() -> int:
    from app.config import settings

    return max(1, int(settings.db_max_candidates))


@lru_cache(maxsize=8)
def _compiled_package_re(pattern: str):
    try:
        return re.compile(pattern, re.IGNORECASE)
    except re.error as exc:
        raise DomainError(
            "DB_PACKAGE_PATTERN_INVALID",
            f"db_package_pattern 非法：{exc}",
            {"field": "RES_DB_PACKAGE_PATTERN"},
        )


def _package_re():
    from app.config import settings

    return _compiled_package_re(settings.db_package_pattern)
def _default_work_root() -> Path:
    """运行时目录：优先 ``settings.data_dir``（部署到 /opt 后 release 目录只读）。

    旧部署在仓库根 ``var/db_source`` 下可写；0.54.x 迁到 /opt 只读 release 后
    ``Path(__file__).parent.parent / "var"`` 会命中 releases/<ver>/var 导致
    ``Permission denied``，故统一改到 ``RES_DATA_DIR``（默认 ./var）。
    """
    try:
        from app.config import settings
        base = Path(settings.data_dir).expanduser()
    except Exception:
        base = Path(__file__).resolve().parent.parent / "var"
    return (base / "db_source").resolve()


WORK_ROOT = _default_work_root()

# v0.23.0：xosadb2update 默认路径做成可配置常量（环境变量 XOSADB2UPDATE_PATH 可覆盖）。
# 不改变 upgrade() 的默认 update_args：仍是 -f -a -e data（保留 data 区，不升级 data 区）。
# v0.28.4：默认改为全局路径 /usr/local/bin/xosadb2update，整机只放一份，所有用户/服务共享。
XOSADB2UPDATE_PATH = "/usr/local/bin/xosadb2update"


# ---------------- 路径智能适配 ----------------

def _xos_base_url() -> str:
    """默认源根（相对工程名拼到这里）；来自配置，未配置即报错。"""
    sources = require_sources()
    return _ensure_trailing_slash(sources[_default_alias(sources)])


def _lan_to_http(spec: str) -> str | None:
    """把局域网路径归一为 http scheme 的地址；无法识别返回 None。"""
    raw = (spec or "").strip()
    if not raw:
        return None
    # Jenkins 的 versions 共享即站点根。只处理已配置源主机的共享路径。
    share = raw.replace("\\", "/")
    if share.lower().startswith("smb://"):
        share = share[6:]
    host, _, path = share.lstrip("/").partition("/")
    if path.startswith("versions/"):
        for source in get_sources().values():
            parsed = urlparse(source)
            if parsed.netloc.lower() == host.lower():
                return _ensure_trailing_slash(
                    f"{parsed.scheme}://{parsed.netloc}/" + path[len("versions/"):]
                )
    # smb://host/path
    if raw.lower().startswith("smb://"):
        rest = raw[6:].lstrip("/")
        return _ensure_trailing_slash(_HTTP_SCHEME + rest.replace("\\", "/"))
    # \\host\path 或 //host/path
    if raw.startswith("\\\\") or raw.startswith("//"):
        rest = raw.lstrip("\\/").replace("\\", "/")
        return _ensure_trailing_slash(_HTTP_SCHEME + rest)
    # host\path（含反斜杠）
    if "\\" in raw:
        return _ensure_trailing_slash(_HTTP_SCHEME + raw.replace("\\", "/"))
    # <主机>/Daily/... 或裸 IPv4
    m = _IPV4_RE.match(raw)
    if m:
        host, path = m.group(1), (m.group(2) or "").replace("\\", "/")
        return _ensure_trailing_slash(_HTTP_SCHEME + host + path)
    return None


def normalize_source(spec: str | None = None, project_path: str | None = None) -> dict:
    """把用户给的 DB 目录规格归一为 {base_url, project_url}。

    接受：配置中的源别名；完整 http(s) URL；局域网地址；缺省回退首个别名（优先 daily）。
    project_path 可为多级（如 XOS_SDK_Daily/10xv_lv），拼到 base 下。
    """
    sources = require_sources()
    spec = (spec or _default_alias(sources)).strip()
    if spec in sources:
        base = sources[spec]
    elif is_http_url(spec):
        base = _ensure_trailing_slash(spec)
    else:
        lan = _lan_to_http(spec)
        if lan:
            base = lan
        else:
            raise DomainError(
                "INVALID_SOURCE",
                f"无法识别的 DB 源：{spec}（用 {'/'.join(sorted(sources))} 或完整 URL）",
            )

    project_url = None
    p = (project_path or "").strip("/")
    if p:
        project_url = base + p + "/"
    return {"source": spec, "base_url": base, "project_url": project_url}


def normalize_project_spec(spec: str | None) -> dict:
    """归一化机型 db_project_name：别名 / URL / 局域网 / 相对工程名。

    返回 {source, base_url, project_url, normalized}。
    - daily/release：当作源根（project_url=None，normalized=别名）
    - 完整 http(s) / 局域网地址：归一为 http URL（末尾 /）
    - 相对工程名（含多级）：拼到 xos_base_url 下
    """
    sources = require_sources()
    raw = (spec or "").strip()
    if not raw:
        raise DomainError("PRODUCT_NO_DB_PROJECT", "db_project_name 为空，无法定位 DB 工程")

    if raw in sources:
        base = sources[raw]
        return {
            "source": raw,
            "base_url": base,
            "project_url": None,
            "normalized": raw,
        }

    if is_http_url(raw):
        url = _ensure_trailing_slash(raw)
        return {
            "source": url,
            "base_url": url,
            "project_url": url,
            "normalized": url,
        }

    lan = _lan_to_http(raw)
    if lan:
        return {
            "source": lan,
            "base_url": lan,
            "project_url": lan,
            "normalized": lan,
        }

    # 相对工程名 / 多级相对路径
    base = _xos_base_url()
    rel = raw.strip("/")
    project_url = base + rel + "/"
    return {
        "source": _default_alias(sources),
        "base_url": base,
        "project_url": project_url,
        "normalized": rel,
    }


def parse_feature_filter(raw) -> list[str]:
    """解析 feature_filter（JSON 数组或逗号分隔）为非空关键字列表。"""
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        return [str(x).strip() for x in raw if str(x).strip()]
    text = str(raw).strip()
    if not text:
        return []
    if text.startswith("["):
        try:
            data = json.loads(text)
        except (json.JSONDecodeError, TypeError):
            data = None
        if isinstance(data, list):
            return [str(x).strip() for x in data if str(x).strip()]
    return [p.strip() for p in re.split(r"[,;]+", text) if p.strip()]


def matches_features(name: str, features: list[str] | None) -> bool:
    """目录名/包名是否包含全部 feature 关键字（AND，大小写不敏感）。"""
    if not features:
        return True
    lower = (name or "").lower()
    return all(f.lower() in lower for f in features if f)


def _tokenize_name(name: str) -> list[str]:
    parts = [p for p in _FEATURE_SPLIT_RE.split(name or "") if p]
    out = []
    for p in parts:
        if p.isdigit():
            continue
        if _DATE_TOKEN_RE.match(p):
            continue
        out.append(p)
    return out


# ---------------- HTTP 基础 ----------------

def _http(url: str, timeout: int | float | None = None) -> str:
    timeout = _http_timeout(timeout)
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return resp.read().decode("utf-8", errors="ignore")
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError) as e:
        raise DomainError("SOURCE_UNREACHABLE", f"无法访问 {url}：{e}")


def url_status(url: str, timeout: int | float | None = None) -> int | None:
    """HEAD 探测返回 HTTP 状态码；网络异常/超时返回 None（404 等错误码原样返回）。"""
    timeout = _http_timeout(timeout)
    try:
        req = urllib.request.Request(url, method="HEAD")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return getattr(resp, "status", None)
    except urllib.error.HTTPError as e:
        return e.code
    except Exception:
        return None


def url_ok(url: str, timeout: int | float | None = None) -> bool:
    timeout = _http_timeout(timeout)
    try:
        req = urllib.request.Request(url, method="HEAD")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status == 200
    except Exception:
        return False


# ---------------- 工程解析（res_db_versions / res_db_upgrade 共用） ----------------
ORIGIN_PROJECT_PATH = "project_path"
ORIGIN_SOURCE = "source"
ORIGIN_PRODUCT = "db_project_name"


def project_leaf_name(spec: str | None) -> str:
    """从工程规格取叶名（basename），供 label / device_db_version 短名过滤。"""
    raw = (spec or "").strip().rstrip("/\\").replace("\\", "/")
    if not raw:
        return ""
    leaf = raw.rsplit("/", 1)[-1]
    return leaf.split("?", 1)[0].split("#", 1)[0].strip()


def is_absolute_project_spec(spec: str | None) -> bool:
    """绝对规格：http(s):// 或 UNC（//host / \\host）。"""
    raw = (spec or "").strip()
    return raw.startswith(("http://", "https://", "\\\\", "//"))


def _source_project_url(norm: dict | None, src: str, path: str) -> str | None:
    """source 派生的工程 URL：有 project_path 时拼接；否则仅绝对 URL 本身可作工程候选。"""
    if not norm or is_absolute_project_spec(path):
        # 绝对 project_path 是显式覆盖，不能再拼到 source 根下生成伪候选
        return None
    if norm.get("project_url"):
        return norm["project_url"]
    if not path and src and not is_source_alias(src):
        return norm.get("base_url")
    return None


def resolve_db_project(
    device_id_project_name: str | None = None,
    source: str | None = None,
    project_path: str | None = None,
) -> dict:
    """解析升级用的 DB 工程；res_db_versions / res_db_upgrade 共用同一份逻辑。

    优先级：
    a. project_path 为绝对 http(s)/UNC → 用它（显式覆盖）；
    b. source 可识别（别名/http(s)/局域网）且 project_path 非空
       → normalize_source(source, project_path)（调用方显式意图优先）；
    c. 有机型 db_project_name → normalize_project_spec(db_project_name)；
    d. 否则 normalize_source(source, project_path)；仍无 project_url → MISSING_PROJECT。

    返回 {project_url, origin, leaf, base_url, candidates:[{url, origin, leaf, reachable, status}]}。
    candidates 为主候选 + 一个不同 URL 的备选；reachable=None 表示尚未探测。
    """
    path = (project_path or "").strip()
    src = (source or "").strip()
    product = (device_id_project_name or "").strip()

    source_norm = None
    if src:
        try:
            source_norm = normalize_source(src, path)
        except DomainError as e:
            raise DomainError(
                "SOURCE_UNSUPPORTED",
                f"该 source 升级未实现：{src}（{e.message}）",
                {"source": src, "candidates": []},
            ) from e

    product_norm = None
    if product:
        try:
            product_norm = normalize_project_spec(product)
        except DomainError:
            product_norm = None

    candidates: list[dict] = []

    def _add(url: str | None, origin: str, leaf_spec: str) -> dict | None:
        if not url:
            return None
        for existing in candidates:
            if existing["url"] == url:
                return existing
        entry = {
            "url": url,
            "origin": origin,
            "leaf": project_leaf_name(leaf_spec or url),
            "reachable": None,
            "status": None,
        }
        candidates.append(entry)
        return entry

    source_url = _source_project_url(source_norm, src, path)
    product_url = (product_norm or {}).get("project_url")

    if is_absolute_project_spec(path):
        primary = _add(normalize_project_spec(path)["project_url"], ORIGIN_PROJECT_PATH, path)
        leaf_spec = path
    elif path and source_url:
        primary = _add(source_url, ORIGIN_SOURCE, path)
        leaf_spec = path
    elif product_url:
        primary = _add(product_url, ORIGIN_PRODUCT, product)
        leaf_spec = product
    elif source_url:
        primary = _add(source_url, ORIGIN_SOURCE, source_url)
        leaf_spec = source_url
    else:
        # source 只是别名（daily/release）且没有 project_path / 机型配置：仍是缺工程
        raise DomainError("MISSING_PROJECT", "需提供 project_path")

    # 备选：机型派生与 source 派生中另一个可用者（去重后最多 2 个候选）
    _add(product_url, ORIGIN_PRODUCT, product)
    _add(source_url, ORIGIN_SOURCE, path or source_url)
    return {
        "project_url": primary["url"],
        "origin": primary["origin"],
        "leaf": project_leaf_name(leaf_spec or primary["url"]),
        "base_url": (source_norm or product_norm or {}).get("base_url"),
        "candidates": candidates[:2],
    }


def probe_db_candidates(resolved: dict, timeout: int | float | None = None) -> dict:
    """就地探测候选可达性；返回同一 resolved（可直接进响应）。"""
    for c in resolved.get("candidates", []):
        c["reachable"] = url_ok(c["url"], timeout=timeout)
        c["status"] = 200 if c["reachable"] else url_status(c["url"], timeout=timeout)
    return resolved


def _unreachable_error(resolved: dict, *, device_label: str | None,
                       source: str | None) -> DomainError:
    lines, hints = [], []
    for c in resolved["candidates"]:
        status = c.get("status")
        shown = status if status is not None else "未知"
        lines.append(f"{c['url']}（origin={c['origin']}, HTTP {shown}）")
        if c["origin"] == ORIGIN_PRODUCT:
            hints.append(
                f"机型 {device_label or '当前设备'} 的 db_project_name={c['url']} 不可达"
                f"（HTTP {shown}），请到 TRES 机型配置修正"
            )
        elif c["origin"] == ORIGIN_SOURCE and source:
            hints.append(f"该 source 升级未实现：source={source} 派生的工程目录 {c['url']} 不可达")
    return DomainError(
        "SOURCE_UNREACHABLE",
        "DB 工程候选均不可达：" + ", ".join(lines),
        {
            "candidates": resolved["candidates"],
            "resolved_project_url": resolved.get("project_url"),
            "fallback_from": None,
            "fallback_to": None,
            "hint": "；".join(hints) or "请检查 DB 服务器可达性或改用可用的 project_path",
        },
    )


def select_db_project(
    resolved: dict,
    *,
    device_label: str | None = None,
    source: str | None = None,
    timeout: int | float | None = None,
) -> dict:
    """探测候选并选出可用工程；全不可达抛 SOURCE_UNREACHABLE（带完整候选与 hint）。"""
    probe_db_candidates(resolved, timeout=timeout)
    candidates = resolved["candidates"]
    chosen = next((c for c in candidates if c["reachable"]), None)
    if chosen is None:
        raise _unreachable_error(resolved, device_label=device_label, source=source)
    resolved["fallback_from"] = None
    resolved["fallback_to"] = None
    if chosen["url"] != resolved["project_url"]:
        resolved["fallback_from"] = resolved["project_url"]
        resolved["fallback_to"] = chosen["url"]
    resolved["project_url"] = chosen["url"]
    resolved["leaf"] = chosen["leaf"]
    resolved["selected"] = chosen
    return resolved


def _entries(url: str) -> list[dict]:
    html = _http(url)
    out = []
    for href in _HREF_RE.findall(html):
        if href in ("../", "./", "/") or href.startswith("?"):
            continue
        out.append({"name": href.rstrip("/"), "is_dir": href.endswith("/"), "href": href})
    return out


def list_projects(base_url: str) -> list[str]:
    return sorted({e["name"] for e in _entries(base_url) if e["is_dir"] and not e["name"].startswith(".")})


# ---------------- 可用性探测 ----------------

def _analyze(target: str) -> dict:
    entries = _entries(target)
    subdirs = [e["name"] for e in entries if e["is_dir"]]
    packages = [e["name"] for e in entries if not e["is_dir"] and _package_re().search(e["name"])]
    numeric = sorted({int(s) for s in subdirs if s.isdigit()}, reverse=True)
    return {
        "subdirs": subdirs, "numeric_versions": numeric,
        "has_latest": "latest" in subdirs, "packages": packages,
    }


def probe_directory(spec: str | None = None, project_path: str | None = None) -> dict:
    """探测提供的 DB 目录是否可用，判断层级并给出可继续的入口。"""
    norm = normalize_source(spec, project_path)
    target = norm["project_url"] or norm["base_url"]
    if not url_ok(target):
        return {"usable": False, "target": target, "reason": "HTTP 不可达", **norm}

    info = _analyze(target)
    if info["packages"]:
        kind = "version"
    elif info["numeric_versions"] or info["has_latest"]:
        kind = "project"
    else:
        kind = "group"
    return {"usable": True, "target": target, "kind": kind, **info, **norm}


# ---------------- 版本发现 ----------------

def _binary_search_highest(project_url: str) -> int | None:
    left, right = 1, MAX_VERSION
    highest = None
    while left <= right:
        mid = (left + right) // 2
        if url_ok(project_url + f"{mid}/", timeout=4):
            highest = mid
            left = mid + 1
        else:
            right = mid - 1
    return highest


def find_versions(project_url: str, version: int | None = None) -> dict:
    """发现工程可用版本：指定版本优先，其次 latest/，再 HTML 解析，最后二分兜底。"""
    project_url = project_url if project_url.endswith("/") else project_url + "/"
    if version is not None:
        u = project_url + f"{version}/"
        if not url_ok(u):
            raise DomainError("VERSION_NOT_FOUND", f"指定版本 {version} 不存在：{u}")
        return {"requested": version, "selected": version, "version_url": u, "strategy": "specified"}

    latest_u = project_url + "latest/"
    if url_ok(latest_u):
        return {"selected": "latest", "version_url": latest_u, "strategy": "latest"}

    probe = _analyze(project_url)
    if probe["numeric_versions"]:
        top = probe["numeric_versions"][0]
        return {"selected": top, "version_url": project_url + f"{top}/",
                "all_versions": probe["numeric_versions"][:_max_candidates()],
                "strategy": "listing"}

    top = _binary_search_highest(project_url)
    if top is None:
        raise DomainError("NO_VERSION", f"未找到任何可用版本：{project_url}")
    return {"selected": top, "version_url": project_url + f"{top}/", "strategy": "binary_search"}


def list_version_features(project_url: str) -> dict:
    """列出工程下版本子目录并提炼特征词（剔除日期与纯数字版本 token）。

    返回 {features:[{name,count,dirs}], versions:[...]}。
    """
    project_url = _ensure_trailing_slash(project_url)
    entries = _entries(project_url)
    versions = sorted(
        {e["name"] for e in entries if e["is_dir"] and not e["name"].startswith(".")}
    )
    stats: dict[str, dict] = {}
    for name in versions:
        for tok in _tokenize_name(name):
            key = tok.lower()
            bucket = stats.setdefault(key, {"name": tok, "count": 0, "dirs": []})
            bucket["count"] += 1
            if name not in bucket["dirs"]:
                bucket["dirs"].append(name)
    features = sorted(stats.values(), key=lambda x: (-x["count"], x["name"].lower()))
    return {"features": features, "versions": versions}


def filter_version_dirs(
    dirs: list[str], features: list[str] | None = None
) -> list[str]:
    """按 feature 关键字（AND）过滤版本目录名。"""
    if not features:
        return list(dirs)
    return [d for d in dirs if matches_features(d, features)]


def select_best_package(packages: list[dict]) -> dict | None:
    """同版本多包时优先 debug，否则选体积最大（无 size 时退回首个）。

    规则对齐 dbxostest.select_best_package / 服务端列表选型。
    """
    if not packages:
        return None
    if len(packages) == 1:
        return packages[0]
    debug = [p for p in packages if "debug" in (p.get("name") or "").lower()]
    if debug:
        return debug[0]
    sized = [p for p in packages if isinstance(p.get("size"), int)]
    if sized:
        return max(sized, key=lambda p: int(p["size"]))
    return packages[0]


def list_packages(
    version_url: str,
    features: list[str] | None = None,
    *,
    select_best: bool = False,
) -> list[dict]:
    """列出版本目录下 CURRENT*.tar.gz；可按 feature 过滤；可选只返回最佳包。

    select_best=True 时返回单元素列表（debug 优先，否则最大包），对齐 dbxostest。
    """
    version_url = _ensure_trailing_slash(version_url)
    html = _http(version_url)
    sizes: dict[str, int] = {}
    for name, size_s in _SIZE_RE.findall(html):
        try:
            sizes[name.rstrip("/")] = int(size_s)
        except ValueError:
            pass

    out = []
    for href in _HREF_RE.findall(html):
        if href in ("../", "./", "/") or href.startswith("?") or href.endswith("/"):
            continue
        name = href.rstrip("/")
        if not _package_re().search(name):
            continue
        if not matches_features(name, features):
            continue
        item = {"name": name, "url": version_url + href}
        if name in sizes:
            item["size"] = sizes[name]
        out.append(item)
    if not out:
        raise DomainError("NO_PACKAGE", f"版本目录无 CURRENT*.tar.gz：{version_url}")
    if select_best:
        best = select_best_package(out)
        return [best] if best else out
    return out[:_max_candidates()]


# ---------------- 设备当前 DB 版本 ----------------

# 合并一次 shell：marker 列表 + /system/version + /etc/version（段间用标记切分）。
_DBV_MARK = "__TRES_DBV__"
_DBV_SHELL = (
    "ls -1 /.DB_* 2>/dev/null; "
    f"echo {_DBV_MARK}; "
    "cat /system/version 2>/dev/null; "
    f"echo {_DBV_MARK}; "
    "cat /etc/version 2>/dev/null"
)
# 常见串：DB_V1.0.0-default_5f21098-unknown_unknown_20261207_094359
# 只抽 build_id / built_at，不猜 J 数字 version。
_SYS_VER_TAIL_RE = re.compile(
    r"_([0-9a-f]{7,40})-.+_(\d{8}_\d{6})\s*$",
    re.IGNORECASE,
)


def _adb(addr: str, cmd: list[str], timeout: int = 8) -> tuple[int, str]:
    full = ["timeout", str(timeout), "adb", *cmd]
    try:
        p = subprocess.run(full, capture_output=True, text=True, timeout=timeout + 2)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except subprocess.TimeoutExpired:
        return 124, "adb 超时"


def _first_usable_version_line(text: str | None) -> str | None:
    """取版本文件首个非空、非明显错误行。"""
    for line in (text or "").replace("\r", "\n").split("\n"):
        s = line.strip()
        if not s:
            continue
        low = s.lower()
        if low.startswith("cat:") or "no such file" in low or "permission denied" in low:
            continue
        if s.startswith("---"):  # dump 分段头泄漏
            continue
        return s
    return None


def _parse_system_version_fields(raw: str | None) -> dict:
    """从 /system|/etc version 原文解析可选 build_id / built_at；失败只保留 raw。"""
    text = (raw or "").strip() or None
    out = {
        "system_version": text,
        "raw": text,
        "build_id": None,
        "built_at": None,
    }
    if not text:
        return out
    m = _SYS_VER_TAIL_RE.search(text)
    if m:
        out["build_id"] = m.group(1).lower()
        out["built_at"] = m.group(2)
    return out


def _split_dbv_shell_output(out: str) -> tuple[str, str, str]:
    """按 __TRES_DBV__ 切成 marker / system / etc 三段（缺段为空串）。"""
    parts = (out or "").split(_DBV_MARK)
    marker = parts[0] if parts else ""
    system = parts[1] if len(parts) > 1 else ""
    etc = parts[2] if len(parts) > 2 else ""
    return marker, system, etc


def device_db_version(ip: str, port: int = 5555, project: str | None = None) -> dict:
    """读取设备当前 DB 版本。

    优先解析 ``/.DB_*`` marker 得到整数 ``version``（``source=db_marker``）。
    无命中时兜底 ``/system/version``，再试 ``/etc/version``（``source=system_version``），
    返回 ``system_version`` / ``raw`` / 可选 ``build_id`` / ``built_at``；
    不把包名 J 号写成 ``version``。全失败则 ``source=none``，不抛异常。
    """
    addr = f"{ip}:{port}"
    try:
        _adb(addr, ["connect", addr], timeout=6)
        _rc, out = _adb(
            addr, ["-s", addr, "shell", _DBV_SHELL], timeout=8,
        )
    except Exception as e:  # adb/子进程异常：降级为空结果，避免 MCP 500
        logger.warning("device_db_version adb failed ip=%s: %s", ip, e)
        return {
            "ip": ip,
            "version": None,
            "files": [],
            "system_version": None,
            "raw": None,
            "build_id": None,
            "built_at": None,
            "source": "none",
        }

    marker_out, system_out, etc_out = _split_dbv_shell_output(out)
    files = [
        os.path.basename(x.strip())
        for x in marker_out.splitlines()
        if x.strip().startswith(".DB_")
    ]
    found = []
    for f in files:
        m = re.match(r"\.DB_(.+?)_(\d+)(?:_(\d+))?$", f)
        if m:
            proj, ver, ts = m.group(1), int(m.group(2)), m.group(3)
            if project is None or project == proj or project.startswith(proj):
                found.append({"project": proj, "version": ver, "timestamp": ts, "file": f})
    if found:
        top = max(found, key=lambda x: x["version"])
        # 有 marker：旧契约字段 + source（不附带 system_*，保持既有键集兼容）
        return {
            "ip": ip,
            "version": top["version"],
            "detail": top,
            "all": found,
            "source": "db_marker",
        }

    raw_line = _first_usable_version_line(system_out) or _first_usable_version_line(etc_out)
    if raw_line:
        fields = _parse_system_version_fields(raw_line)
        return {
            "ip": ip,
            "version": None,
            "files": files,
            **fields,
            "source": "system_version",
        }

    return {
        "ip": ip,
        "version": None,
        "files": files,
        "system_version": None,
        "raw": None,
        "build_id": None,
        "built_at": None,
        "source": "none",
    }


# ---------------- 下载 / 解压 ----------------

def download_package(package_url: str, label: str) -> dict:
    WORK_ROOT.mkdir(parents=True, exist_ok=True)
    name = package_url.rsplit("/", 1)[-1]
    dest = WORK_ROOT / label.replace("/", "_") / name
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        with urllib.request.urlopen(package_url, timeout=60) as r, open(dest, "wb") as f:
            shutil.copyfileobj(r, f)
    except Exception as e:
        raise DomainError("DOWNLOAD_FAILED", f"下载失败 {package_url}：{e}")
    return {"package": str(dest), "name": name, "size": dest.stat().st_size}


def extract_and_find_ini(package_path: str, keep: bool = False) -> dict:
    tmp = tempfile.mkdtemp(prefix="dbxos_", dir=str(WORK_ROOT))
    try:
        with tarfile.open(package_path, "r:gz") as tf:
            tf.extractall(tmp)
    except (tarfile.TarError, OSError) as e:
        shutil.rmtree(tmp, ignore_errors=True)
        raise DomainError("EXTRACT_FAILED", f"解压失败：{e}")
    ini = None
    for pat in ("qmimages/script.ini", "*/qmimages/script.ini", "*/*/qmimages/script.ini"):
        hits = glob.glob(os.path.join(tmp, pat))
        if hits:
            ini = hits[0]
            break
    if ini is None:
        raise DomainError("NO_SCRIPT_INI", f"解压目录未找到 qmimages/script.ini：{tmp}")
    return {"extract_dir": tmp, "script_ini": ini, "keep": keep}


# ---------------- 升级 ----------------

def upgrade(ip: str, script_ini: str, update_args: str = "-f -a -e data",
            timeout: int = 600) -> dict:
    xosadb2update = (
        os.environ.get("XOSADB2UPDATE_PATH")
        or shutil.which("xosadb2update")
        or XOSADB2UPDATE_PATH
    )
    cmd = [xosadb2update, *update_args.split(), "-i", ip, script_ini]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise DomainError("UPGRADE_TIMEOUT", "升级超时")
    out = (p.stdout or "") + (p.stderr or "")
    if p.returncode != 0:
        raise DomainError("UPGRADE_FAILED", f"升级失败（{p.returncode}）：{out[-500:]}")
    return {"ok": True, "ip": ip, "output_tail": out[-800:], "finished_at": utcnow().isoformat()}


# ---------------- 缓存回收（v0.28.3） ----------------

def discard_work(package_path: str | None, extract_dir: str | None) -> dict:
    """删掉本次下载的包与解压目录（端到端升级结束后调用，script.ini 已用完）。"""
    freed = 0
    removed: list[str] = []
    pkg = Path(package_path) if package_path else None
    if pkg is not None and pkg.exists():
        try:
            freed += pkg.stat().st_size
            pkg.unlink()
            removed.append(str(pkg))
        except OSError as e:
            logger.warning("discard package %s failed: %s", pkg, e)
    if pkg is not None:
        try:
            if pkg.parent.exists() and not any(pkg.parent.iterdir()):
                pkg.parent.rmdir()
        except OSError:
            pass
    ext = Path(extract_dir) if extract_dir else None
    if ext is not None and ext.exists():
        try:
            freed += sum(f.stat().st_size for f in ext.rglob("*") if f.is_file())
            shutil.rmtree(ext)
            removed.append(str(ext))
        except OSError as e:
            logger.warning("discard extract dir %s failed: %s", ext, e)
    return {"removed": removed, "freed_bytes": freed}


def prune_work_root(keep_days: int | None = None, keep_per_label: int | None = None) -> dict:
    """按保留策略清 var/db_source（下载前调用，避免越积越多）。"""
    from app import cache_prune

    result = cache_prune.prune_db_source(keep_days=keep_days, keep_per_label=keep_per_label)
    return {
        "deleted_count": int(result.get("deleted_count", 0) or 0),
        "freed_bytes": int(result.get("freed_bytes", 0) or 0),
    }
