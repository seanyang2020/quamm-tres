"""0.54.34：PowerRes 插线板总览聚合（多设备/多通道/部分离线/未绑定）。"""
from __future__ import annotations

from app.domain import powerres
from app.domain import wirelog
from app.migrations import migrate


def _session(db):
    s = db.session()
    migrate(s)
    return s


def _add_node(session, name="ov-n"):
    return wirelog.provision_host(session, display_name=name, operator="t")


def test_aggregate_devices_multi_dev_partial_offline_unbound(db):
    s = _session(db)
    try:
        n1 = _add_node(s, "ov-a")
        n2 = _add_node(s, "ov-b")
        nid1, nid2 = n1["node_id"], n2["node_id"]

        # 节点1：relay1 两通道（一 online / 一 failed），未绑定；relay2 单通道 online 已绑
        powerres.sync_inventory(s, nid1, [
            {
                "id": "relay1",
                "name": "板A",
                "com": "COM7",
                "location": "机柜-1",
                "driver": "bull-gn315",
                "channels": [
                    {"ch": 1, "endpoint": "tcp://127.0.0.1:9201", "state": "on"},
                    {"ch": 2, "endpoint": "tcp://127.0.0.1:9202", "state": "failed"},
                ],
            },
            {
                "id": "relay2",
                "name": "板B",
                "com": "COM8",
                "location": "机柜-2",
                "driver": "relay4",
                "channels": [
                    {"ch": 1, "endpoint": "tcp://127.0.0.1:9211", "state": "on"},
                ],
            },
        ])
        # 节点2：单设备四通道，全无状态 → unknown；未绑定
        powerres.sync_inventory(s, nid2, [
            {
                "id": "strip1",
                "name": "板C",
                "com": "COM9",
                "channels": [
                    {"ch": 1, "endpoint": "tcp://127.0.0.1:9301"},
                    {"ch": 2, "endpoint": "tcp://127.0.0.1:9302"},
                    {"ch": 3, "endpoint": "tcp://127.0.0.1:9303"},
                    {"ch": 4, "endpoint": "tcp://127.0.0.1:9304"},
                ],
            },
        ])

        from app.constants import DeviceStatus, HealthLevel
        from app.models import Device
        from app.utils import utcnow

        now = utcnow()
        s.add(Device(
            device_id="dev_ov",
            display_name="dev_ov",
            model_class=None,
            status=DeviceStatus.AVAILABLE,
            health_level=HealthLevel.L3,
            owner="t",
            source="mock",
            ip="10.0.0.9",
            adb_port=5555,
            created_at=now,
            last_seen_at=now,
        ))
        s.flush()
        powerres.bind(
            s, nid1, "relay2", 1, "tcp://127.0.0.1:9211",
            device_id="dev_ov",
        )

        items = (
            powerres.list_inventory(s, nid1)
            + powerres.list_inventory(s, nid2)
        )
        devices = powerres.aggregate_devices(items)
        assert len(devices) == 3

        by_key = {(d["node_id"], d["power_dev"]): d for d in devices}
        a = by_key[(nid1, "relay1")]
        assert a["name"] == "板A"
        assert a["location"] == "机柜-1"
        assert a["driver"] == "bull-gn315"
        assert a["com"] == "COM7"
        assert a["channels"] == 2
        assert a["online_channels"] == 1
        assert a["failed_channels"] == 1
        assert a["bound_channels"] == 0
        assert a["status"] == "partial"

        b = by_key[(nid1, "relay2")]
        assert b["bound_channels"] == 1
        assert b["status"] == "online"
        assert b["location"] == "机柜-2"

        c = by_key[(nid2, "strip1")]
        assert c["channels"] == 4
        assert c["online_channels"] == 0
        assert c["bound_channels"] == 0
        assert c["status"] == "unknown"
        assert c["location"] is None  # 老客户端未上报
    finally:
        s.close()


def test_aggregate_devices_empty_and_missing_location(db):
    assert powerres.aggregate_devices([]) == []
    assert powerres.aggregate_devices(None) == []
    # 通道行缺 location → 设备行 location=None，不报错
    rows = [{
        "node_id": "n1",
        "power_dev": "r1",
        "channel": 1,
        "state": "on",
        "bound": False,
    }]
    out = powerres.aggregate_devices(rows)
    assert len(out) == 1
    assert out[0]["location"] is None
    assert out[0]["status"] == "online"
