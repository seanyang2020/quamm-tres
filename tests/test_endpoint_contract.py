"""Exercise the pinned deskserialhub submodule or a DESKSERIALHUB_ROOT checkout."""
import os
from pathlib import Path

import pytest

from app.domain import catalog, comres, wirelog
from app.migrations import migrate
from app.models import Device, WireLogPortBinding
from app.utils import utcnow


@pytest.fixture(autouse=True)
def endpoint_checkout(monkeypatch):
    override = os.getenv("DESKSERIALHUB_ROOT")
    default_root = Path(__file__).resolve().parents[1] / "vendor" / "deskserialhub"
    root = Path(override).expanduser().resolve() if override else default_root
    if not (root / "registrar" / "collector.py").is_file():
        hint = "Check DESKSERIALHUB_ROOT" if override else "Run git submodule update --init --recursive"
        pytest.fail(f"Missing registrar/collector.py under {root}. {hint}.", pytrace=False)
    monkeypatch.syspath_prepend(str(root))


@pytest.mark.register_reach
def test_endpoint_to_detail(db, monkeypatch):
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


def test_power_reporter_to_tres(db, monkeypatch):
    """Use the real reporter and HTTP handler against an isolated test database."""
    import json
    from types import SimpleNamespace
    from urllib.parse import urlsplit

    from starlette.testclient import TestClient
    from registrar.config import TresConfig
    from registrar.powerres import PowerResReporter
    from registrar.tres_client import TresClient
    from app.main import app
    from app.models import PowerResInventory

    with db.session() as s:
        host = wirelog.provision_host(s, display_name="power-contract", operator="test")
    client = TestClient(app)
    sent = []

    def forward(request, **kwargs):
        sent.append(request)
        headers = dict(request.header_items())
        response = client.post(urlsplit(request.full_url).path, content=request.data, headers=headers)
        assert response.status_code == 200, response.text
        return SimpleNamespace(status=response.status_code, headers=response.headers,
                               read=lambda: response.content, close=lambda: None), "read"

    nid = host["node_id"]
    cfg = TresConfig(base_url="http://testserver", node_token=host["node_token"], node_id=nid)
    transport = TresClient(cfg, retries=0, reachability=None)
    monkeypatch.setattr(transport, "_open_split", forward)
    reporter = PowerResReporter(transport)
    assert reporter.sync(nid, [], revision=1)
    rows = [{"id": "rack", "channels": [{"ch": 1, "endpoint": "tcp://127.0.0.1:9200"}]}]
    assert reporter.sync(nid, rows, revision=2)
    assert transport.powerres_sync(json.loads(sent[0].data))["ignored"]
    with db.session() as s:
        assert s.query(PowerResInventory).one().power_dev == "rack"
    assert reporter.sync(nid, [], revision=3)
    with db.session() as s:
        assert s.query(PowerResInventory).count() == 0
