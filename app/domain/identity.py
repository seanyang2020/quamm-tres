"""设备身份 MAC / SN 匹配公共模块（0.54.27）。

占位 MAC 启发式与归一化匹配键；catalog / comres / wirelog / fleet 脚本共用。
"""
from __future__ import annotations

import re

from sqlalchemy.orm import Session

from app.constants import DeviceStatus
from app.models import Device, DeviceMacAlias

# 工厂占位等显式 denylist（归一化 12 位 hex，无冒号）
_PLACEHOLDER_MAC_DENYLIST = frozenset({
    "04a1a2a3a4a5",  # eth0 工厂占位 04:a1:a2:a3:a4:a5
})


def board_sn(value):
    sn = str(value or "").strip()
    if sn.lower() in {"unknown", "null", "none", "0123456789", "0123456789abcdef", "1234567890"}:
        return None
    if len(sn) >= 4 and len(set(sn.lower())) == 1 and sn[0].lower() in "0f":
        return None
    return sn or None


def mac_match_key(value: str | None) -> str | None:
    """MAC 匹配键：小写并去掉 ``:`` / ``-`` / 空白 → 12 位 hex。

    非法输入返回 None（不可作指纹，亦非「占位」语义）。
    """
    if not value:
        return None
    key = re.sub(r"[:\-\s]", "", str(value).strip().lower())
    if re.fullmatch(r"[0-9a-f]{12}", key):
        return key
    return None


def _mac_bytes(key: str) -> list[int]:
    return [int(key[i : i + 2], 16) for i in range(0, 12, 2)]


def is_placeholder_mac(value: str | None) -> bool:
    """是否为工厂/无效占位 MAC（合法 12 hex 且命中启发式）。

    非法 MAC 返回 False（由 ``is_usable_mac`` 判不可用）。
    ``fe:`` / ``02:`` 本地管理位单独不构成占位。
    """
    key = mac_match_key(value)
    if key is None:
        return False

    if key in _PLACEHOLDER_MAC_DENYLIST:
        return True
    if key == "000000000000" or key == "ffffffffffff":
        return True

    b = _mac_bytes(key)

    # 六字节全同
    if len(set(b)) == 1:
        return True

    # 六字节等差且公差 ≠ 0
    step = b[1] - b[0]
    if step != 0 and all(b[i] - b[i - 1] == step for i in range(2, 6)):
        return True

    # 任意连续 ≥5 字节、步长 ±1
    for start in range(0, 2):  # windows of length 5: indices 0..4 or 1..5
        window = b[start : start + 5]
        d = window[1] - window[0]
        if d in (1, -1) and all(window[i] - window[i - 1] == d for i in range(2, 5)):
            return True

    return False


def is_usable_mac(value: str | None) -> bool:
    """合法归一化键且非占位 → 可作为设备指纹。"""
    return mac_match_key(value) is not None and not is_placeholder_mac(value)


def comres_tombstone_keys(mac: str | None, sn: str | None) -> list[str]:
    """COMRes 忽略名单 match_key 共享拼装（0.54.38 统一口径）。

    - mac：``mac_match_key`` 归一化（占位/非法 MAC 不作键）；
    - sn：strip 后统一大写归一（写表与查询两侧同源，避免大小写漂移）。
    catalog（写/清 tombstone）与 comres（心跳查询）共用，禁止各自另拼。
    """
    keys: list[str] = []
    if is_usable_mac(mac):
        mk = mac_match_key(mac)
        if mk:
            keys.append(f"mac:{mk}")
    sn_val = (sn or "").strip().upper()
    if sn_val:
        keys.append(f"sn:{sn_val}")
    return keys


def comres_port_tombstone_key(
    node_id: str | None, usb_serial: str | None = None,
    com_name: str | None = None,
) -> str | None:
    """端口级忽略名单 match_key（0.54.40）：``port:<node_id>:<usb_serial 或 com_name>``。

    优先 usb_serial（适配器序列号，换板不变）；缺 usb_serial 用 com_name 兜底。
    catalog（写）与 comres（心跳查询）共用，禁止各自另拼。
    """
    nid = (node_id or "").strip()
    if not nid:
        return None
    ident = (usb_serial or "").strip() or (com_name or "").strip()
    if not ident:
        return None
    return f"port:{nid}:{ident}"


def match_device_by_identity(
    session: Session,
    probe: dict,
) -> tuple[Device | None, str | None]:
    """按 MAC → SN → asset_tag →（serial 无 mac/sn 时 IP）命中设备。

    - 活体优先（排除 retired）；占位 MAC 不作匹配键。
    - 活体未命中时，按可用 MAC / 非空 SN 尝试唯一 retired 命中（不在此清 retired_at）。
    - DB 行若 mac 为占位，不能被 MAC 键命中。

    返回 ``(device|None, matched_by|None)``；``matched_by`` 为
    ``mac`` / ``sn`` / ``asset_tag`` / ``ip``。
    """
    mac_raw = probe.get("mac")
    sn_raw = board_sn(probe.get("sn"))
    tag_raw = (probe.get("asset_tag") or "").strip() or None
    ip_raw = str(probe.get("ip") or "").strip() or None

    # ---- 活体：MAC ----
    if is_usable_mac(mac_raw):
        want = mac_match_key(mac_raw)
        rows = (
            session.query(Device)
            .filter(Device.mac.isnot(None), Device.status != DeviceStatus.RETIRED)
            .all()
        )
        for dev in rows:
            if is_usable_mac(dev.mac) and mac_match_key(dev.mac) == want:
                return dev, "mac"

        alias = session.get(DeviceMacAlias, want)
        if alias:
            dev = session.get(Device, alias.device_id)
            if dev and dev.status not in (DeviceStatus.IGNORED, DeviceStatus.RETIRED):
                if sn_raw and dev.sn and dev.sn != sn_raw:
                    from app.domain.catalog import DomainError
                    raise DomainError("IDENTITY_CONFLICT", "网卡别名与设备 SN 冲突")
                return dev, "mac"

    # ---- 活体：SN ----
    if sn_raw:
        found = (
            session.query(Device)
            .filter(Device.sn == sn_raw, Device.status != DeviceStatus.RETIRED)
            .first()
        )
        if found is not None:
            return found, "sn"

    # ---- 活体：asset_tag ----
    if tag_raw:
        found = (
            session.query(Device)
            .filter(Device.asset_tag == tag_raw, Device.status != DeviceStatus.RETIRED)
            .first()
        )
        if found is not None:
            return found, "asset_tag"

    # ---- 活体：IP 兜底（无可用 mac/sn 时命中 source=serial）----
    if ip_raw and not is_usable_mac(mac_raw) and not sn_raw:
        found = (
            session.query(Device)
            .filter(
                Device.ip == ip_raw,
                Device.source == "serial",
                Device.status != DeviceStatus.RETIRED,
            )
            .first()
        )
        if found is not None:
            return found, "ip"

    # ---- 唯一 retired：可用 MAC ----
    if is_usable_mac(mac_raw):
        want = mac_match_key(mac_raw)
        hits = [
            d
            for d in session.query(Device)
            .filter(Device.mac.isnot(None), Device.status == DeviceStatus.RETIRED)
            .all()
            if is_usable_mac(d.mac) and mac_match_key(d.mac) == want
        ]
        if len(hits) == 1:
            return hits[0], "mac"
        if hits:
            return None, None  # 多命中不复活

    # ---- 唯一 retired：SN ----
    if sn_raw:
        hits = (
            session.query(Device)
            .filter(Device.sn == sn_raw, Device.status == DeviceStatus.RETIRED)
            .all()
        )
        if len(hits) == 1:
            return hits[0], "sn"
        if hits:
            return None, None

    return None, None
