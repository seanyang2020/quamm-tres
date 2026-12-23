import json
import pytest
from app.domain import catalog, comres, device_review, network_identity as net, serial_link
from app.domain.probe import ProbeResult
from app.models import Device, ProductType, WireLogPortBinding
from app.utils import utcnow
from test_comres_fingerprint import ETH, _dual, _prov, _seed_device, session, client, admin_cookie

IP = "172.16.10.192"
pytestmark = pytest.mark.register_reach


@pytest.fixture
def fixture(session, monkeypatch):
    monkeypatch.setattr(comres, "_tcp_probe", lambda *a: (True, None))
    host = _prov(session)
    def register():
        comres.register(session, host["node_token"], _dual(host, (ETH,)))
        return session.query(WireLogPortBinding).one()
    session.add(ProductType(created_at=utcnow(), type_code="demo", display_name="demo", defconfig="project_demo_defconfig"))
    session.commit()
    return register


def formal(session):
    d = _seed_device(session, ip=IP)
    d.source = "real"
    d.model_class = "demo"
    session.commit()
    return d


@pytest.mark.parametrize("case", ["matching", "missing", "different", "locked", "stale", "other_mac"])
def test_ip_needs_independent_proof(session, fixture, case):
    from datetime import timedelta
    d = formal(session)
    if case == "locked":
        d.locked = True
    if case == "other_mac":
        d.mac = "00:22:33:44:55:66"
    if case != "missing":
        stamp = utcnow() - timedelta(days=1 if case == "stale" else 0)
        serial_link.record_adb_probe(d, stamp, ProbeResult("L3", mac="00:22:33:44:55:66" if case == "different" else ETH))
    session.commit()
    binding = fixture()
    assert session.query(Device).count() == 1
    if case == "matching":
        assert binding.bound_device_id == d.device_id and d.mac == ETH and d.model_class == "demo"
    else:
        assert not binding.bound_device_id and d.mac != ETH


def test_automatic_classification(session, fixture):
    b = fixture()
    d = session.get(Device, b.bound_device_id)
    assert device_review.pending(d)
    d.project_name = "demo"
    assert device_review.suggest(session, d) == (["demo"], "工程或固件特征", False)
    probe = ProbeResult("L3", mac=ETH, extra={"build_info": {"defconfig_src": "product/demo/project_demo_defconfig"}})
    session.add(ProductType(created_at=utcnow(), type_code="ambiguous", display_name="same", defconfig="project_demo_defconfig"))
    session.flush()
    device_review.auto_classify(session, d, probe)
    assert not d.model_class
    session.get(ProductType, "ambiguous").enabled = False
    session.flush()
    device_review.auto_classify(session, d, probe)
    assert d.model_class == "demo"


def test_review_admin(session, fixture, client, admin_cookie):
    b = fixture()
    did = b.bound_device_id
    client.cookies.update(admin_cookie)
    row = next(d for d in client.get("/api/devices").json() if d["device_id"] == did)
    assert not row["claimable"] and not row["review"]["duplicates"]
    r = client.put("/api/devices/" + did, json={"model_class": "demo"})
    assert r.status_code == 200, r.text
    session.expire_all()
    assert session.get(Device, did).model_class == "demo"


@pytest.mark.parametrize("case", ["ok", "mismatch", "locked", "manual", "race"])
def test_verify_and_merge(session, fixture, case, monkeypatch):
    b = fixture()
    source = b.bound_device_id
    keep = formal(session)
    target = keep.device_id
    if case == "manual":
        b.auto_device_id = b.allocated_by = None
    if case == "locked":
        keep.locked = True
    session.commit()
    def read(ip, port):
        assert (ip, port) == (IP, 5555)
        assert case not in ("manual", "locked")
        if case == "race":
            session.get(Device, target).locked = True
            session.commit()
        return set() if case == "mismatch" else {ETH.replace(":", "")}
    monkeypatch.setattr(net, "read_adb_macs", read)
    def merge():
        catalog.device_duplicate_merge(session, source, target, "admin", True)
    if case == "ok":
        merge()
        assert keep.mac == ETH and keep.model_class == "demo"
        assert b.bound_device_id == b.auto_device_id == target
        assert session.get(Device, source).status == "retired"
        assert fixture().bound_device_id == target
    else:
        with pytest.raises(catalog.DomainError):
            merge()
        session.rollback()
        assert b.bound_device_id == source and not keep.mac


@pytest.mark.parametrize("lease_on_source", [True, False])
def test_merge_protects_both_leases(session, db, fixture, monkeypatch, lease_on_source):
    from test_device_adb_uniqueness import _mk_lease
    from app.models import Principal
    b = fixture()
    source = b.bound_device_id
    target = formal(session).device_id
    _mk_lease(db, source if lease_on_source else target, session.query(Principal).first().email)
    monkeypatch.setattr(net, "read_adb_macs", lambda *args: pytest.fail("leased device was probed"))
    with pytest.raises(catalog.DomainError):
        catalog.device_duplicate_merge(session, source, target, "admin", True)
    assert b.bound_device_id == source


def test_same_batch_reused_ip_is_not_a_new_device(session, monkeypatch):
    monkeypatch.setattr(comres, "_tcp_probe", lambda *a: (True, None))
    host = _prov(session)
    body = _dual(host, (ETH,))
    second = json.loads(json.dumps(body["ports"][0]))
    second.update(com="COM17", endpoint="tcp://10.9.0.1:9261", usb_serial="BRIDGE2")
    second["fingerprint"]["net"][0]["mac"] = second["fingerprint"]["identity"]["mac"] = "00:0e:c6:7b:24:bb"
    body["ports"].append(second)
    comres.register(session, host["node_token"], body)
    assert not session.query(Device).count()


def test_read_mac_requires_real_shell_output(monkeypatch):
    from app.domain import prober_real
    def shell(cmd, timeout):
        if cmd[0] == "connect":
            return 0, "already connected to 172.16.10.192:5555"
        return (0, ETH) if "wlan0" in cmd[-1] else (1, "")
    monkeypatch.setattr(prober_real, "_run", shell)
    assert net.read_adb_macs(IP, 5555) == {ETH.replace(":", "")}
    monkeypatch.setattr(prober_real, "_run", lambda *a: (0, "not connected"))
    with pytest.raises(catalog.DomainError):
        net.read_adb_macs(IP, 5555)


@pytest.mark.parametrize("remove_audit", [False, True])
def test_merge_unshared_port_needs_original_audit(session, fixture, monkeypatch, remove_audit):
    from app.models import WireLogAudit
    b = fixture()
    source = b.bound_device_id
    session.delete(b)
    if remove_audit:
        session.query(WireLogAudit).delete()
    session.commit()
    target = formal(session).device_id
    monkeypatch.setattr(net, "read_adb_macs", lambda *args: {ETH.replace(":", "")})
    if remove_audit:
        with pytest.raises(catalog.DomainError):
            net.merge_adb(session, target, source, "admin")
    else:
        outcome = net.merge_adb(session, target, source, "admin")
        assert not outcome["binding_moved"]
        assert not session.query(WireLogPortBinding).count()
        assert session.get(Device, target).mac == ETH
