"""DeskSerialHub 写入最低版本。独立于可选提示策略，不拦截升级包和清单。"""
from fastapi import Body, HTTPException, Request

from app.domain.comres import parse_client_semver, _semver_lt

MIN_DESK_VERSION = "1.2.43"
_MINIMUM = parse_client_semver(MIN_DESK_VERSION)


def is_registrar(value) -> bool:
    return isinstance(value, str) and value.strip().lower().startswith("elsb-registrar/")


def require_desk_version(request: Request, payload: dict, *, stored_sw=None) -> bool:
    """按上报器标识区分 DeskSerialHub 和其他共用北向接口的节点。"""
    header = request.headers.get("X-DeskSerialHub-Version")
    if header is None and "app_version" not in payload and not any(is_registrar(marker) for marker in (
        request.headers.get("user-agent"), payload.get("sw_version"),
        payload.get("client_version"), stored_sw,
    )):
        return False
    # 缺字段时不能回填历史版本，否则旧进程会借用新进程的准入资格。
    versions = [header] if header is not None else []
    if "app_version" in payload or not versions:
        versions.append(payload.get("app_version"))
    for version in versions:
        parsed = parse_client_semver(version) if isinstance(version, str) and len(version) <= 32 else None
        if parsed is None or _semver_lt(parsed, _MINIMUM):
            raise HTTPException(status_code=426, detail={
                "code": "DESKSERIALHUB_UPGRADE_REQUIRED",
                "min_version": MIN_DESK_VERSION, "enforce": True,
                "message": f"请将 DeskSerialHub 升级至 {MIN_DESK_VERSION} 或更高版本，保持原标准版或 RSB 版。",
            }, headers={"Upgrade": f"DeskSerialHub/{MIN_DESK_VERSION}"})
    return True


async def endpoint_payload(request: Request, payload: dict = Body(...)) -> dict:
    require_desk_version(request, payload)
    return payload


async def unregister_payload(request: Request, payload: dict = Body(...)) -> dict:
    if require_desk_version(request, payload):
        ports = payload.get("ports") or [payload]
        if not isinstance(ports, list) or any(
            not isinstance(port, dict) or not str(port.get("endpoint") or "").strip()
            for port in ports
        ):
            raise HTTPException(status_code=400, detail="DeskSerialHub 注销必须提供 endpoint")
    return payload
