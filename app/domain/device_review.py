"""串口自动发现的设备在确认前不进入正式调度池。"""
from app.domain import audit
from app.domain.identity import is_usable_mac, mac_match_key
from app.models import Device, ProductType, WireLogPortBinding


def pending(d):
    return d.register_channel == "comres_tcp" and not (d.model_class or "").strip()


def hardware_keys(result):
    extra = result.extra or {}
    return sorted({mac_match_key(m) for m in
                   (getattr(result, "mac", None), extra.get("eth_mac"), extra.get("wlan_mac"))
                   if isinstance(m, str) and is_usable_mac(m)})


def _name(value):
    return value.strip().split("/")[-1].casefold() if isinstance(value, str) else ""


def suggest(session, d, build=None):
    """仅完整编译配置唯一匹配允许自动归类。其他字段只提供人工候选。"""
    from app.domain.serial_link import _json_obj
    if build is None:
        build = (_json_obj(d.eng_config) or {}).get("build_info")
    build = build if isinstance(build, dict) else {}
    configs = {_name(build.get(k)) for k in ("defconfig_src", "gz_filename")} - {""}
    products = session.query(ProductType).filter(ProductType.enabled.is_(True)).all()
    exact = {p.type_code for p in products if _name(p.defconfig) in configs}
    if exact:
        return sorted(exact), "编译配置", len(configs) == len(exact) == 1
    hints = {_name(v) for v in (d.project_name, d.board_dt, d.product_model, d.product_name,
                                build.get("project"))} - {""}
    candidates = {p.type_code for p in products if
                  _name(p.type_code) in hints or _name(p.display_name) in hints
                  or (d.build_config and d.build_config == p.build_config)
                  or (d.fw_family_key and d.fw_family_key == p.fw_family_key)}
    # 同一工程的已登记设备可能属于不同产品，全部列出供人核实。
    if d.project_name:
        known = {mc for mc, in session.query(Device.model_class).filter(
            Device.project_name == d.project_name, Device.status.notin_(("retired", "ignored")))}
        candidates.update(p.type_code for p in products if p.type_code in known)
    return sorted(candidates), "工程或固件特征" if candidates else "缺少可靠特征", False


def protected(session, d):
    from app.domain import comres, network_identity
    from app.domain.serial_link import _json_obj
    from app.models import QueueEntry
    return (bool((_json_obj(d.eng_config) or {}).get("manual_identity"))
            or session.query(QueueEntry).filter(QueueEntry.target_type == "device",
                QueueEntry.target_code == d.device_id, QueueEntry.state.in_(("QUEUED", "OFFERED"))).first() is not None
            or d.locked or d.status not in ("available", "pending", "offline")
            or d.device_id in network_identity.active_ids(session)
            or any(comres._is_allocated(b) or not comres._automatic_relation(b)
                   for b in session.query(WireLogPortBinding).filter_by(bound_device_id=d.device_id)))


def classify(session, d, code, actor, basis):
    from app.domain import consistency, network_identity
    if not pending(d) or protected(session, d) or consistency.find_adb_duplicate_ids(session, d):
        network_identity.reject("存在重复设备、人工绑定或使用中的资源，或品类已更新")
    product = session.get(ProductType, code) if isinstance(code, str) else None
    if not product or not product.enabled:
        network_identity.reject("请选择有效品类")
    d.model_class = code
    audit.record(session, actor, "device_classify", d.device_id, detail={"type": code, "basis": basis})


def auto_classify(session, d, result):
    from app.domain import network_identity as net, consistency
    if not pending(d) or not is_usable_mac(d.mac):
        return
    key = mac_match_key(d.mac)
    if net.local(key) or key not in hardware_keys(result):
        return
    codes, basis, certain = suggest(session, d, (result.extra or {}).get("build_info") or {})
    if certain and not protected(session, d) and not consistency.find_adb_duplicate_ids(session, d):
        classify(session, d, codes[0], "system", basis)
