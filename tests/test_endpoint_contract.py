"""Exercise the pinned deskserialhub submodule or a DESKSERIALHUB_ROOT checkout."""
import os
from pathlib import Path

import pytest

from app.domain import catalog, comres, wirelog
from app.migrations import migrate
from app.models import Device, WireLogPortBinding
from app.utils import utcnow


@pytest.mark.register_reach
def test_endpoint_to_detail(db, monkeypatch):
    override = os.getenv("DESKSERIALHUB_ROOT")
    default_root = Path(__file__).resolve().parents[1] / "vendor" / "deskserialhub"
    root = Path(override).expanduser().resolve() if override else default_root
    if not (root / "registrar" / "collector.py").is_file():
        hint = "Check DESKSERIALHUB_ROOT" if override else "Run git submodule update --init --recursive"
        pytest.fail(f"Missing registrar/collector.py under {root}. {hint}.", pytrace=False)
    monkeypatch.syspath_prepend(str(root))
    from registrar.collector import StandaloneCollector

    monkeypatch.setattr(comres, "_tcp_probe", lambda *args: (True, None))
    with db.session() as session:
        migrate(session)
        host = wirelog.provision_host(session, display_name="offline-fixture", operator="t")
        did = "dev_c8bafc5fa0"
        session.add(Device(device_id=did, display_name="fixture", sn="BMG26500099",
                           owner="t", source="serial", status="offline", health_level="L0",
                           created_at=utcnow()))
        session.commit()
        port = {"com": "COM3", "sn": "1a86:55d3:586D017905", "online": True,
                "tcp_endpoint": "tcp://127.0.0.1:20041",
                "fingerprint": {"schema": "fp.v2", "identity": {
                    "sn": "BMG26500099", "sn_src": "cmd"}}}
        rows = StandaloneCollector.build_ports([port])
        assert rows[0]["usb_serial"] == port["sn"]
        assert rows[0]["sn"] == "BMG26500099"
        payload = {"node_id": host["node_id"], "local_ip": "127.0.0.1", "ports": rows}
        comres.register(session, host["node_token"], payload)
        session.expire_all()
        b = session.query(WireLogPortBinding).one()
        assert b.allocated_by == "auto:fp_sn" and b.bound_device_id == did
        info = catalog.device_info(session, did)
        assert (info["serial_ports"], info["serial_openable"], info["status"]) == (1, True, "available")
        port["fingerprint"] = None
        payload["ports"] = StandaloneCollector.build_ports([port])
        assert payload["ports"][0]["identity_state"] == "unknown"
        comres.heartbeat(session, host["node_token"], payload)
        info = catalog.device_info(session, did)
        assert (info["serial_ports"], info["serial_openable"], info["status"]) == (0, False, "offline")
        assert session.query(Device).count() == 1
