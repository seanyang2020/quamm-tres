"""0.54.33/0.54.34：deskserialhub 位置字段合并进 config_json + API 暴露。"""
from __future__ import annotations

from app.domain import comres, wirelog
from app.migrations import migrate
from app.models import WireLogNode


def _prov(session, name="loc"):
    return wirelog.provision_host(session, display_name=name, operator="t")


def _session(db):
    s = db.session()
    migrate(s)
    return s


def test_heartbeat_merges_location_fields_keeps_old_keys(db):
    s = _session(db)
    try:
        p = _prov(s, "loc-merge")
        comres.register(s, p["node_token"], {
            "node_id": p["node_id"], "local_ip": "10.9.50.1",
            "config": {"http_port": 8780, "console_host": "127.0.0.1",
                       "keepalive_enabled": True},
            "ports": [{"com": "COM1", "endpoint": "tcp://10.9.50.1:9101",
                       "health_state": "online"}],
        })
        hb = comres.heartbeat(s, p["node_token"], {
            "node_id": p["node_id"],
            "advertise_host": "203.0.113.10",
            "console_url": "http://203.0.113.10:8780/",
            "tcp_base_port": 9100,
            "tcp_port_count": 4,
            "machine_name": "desk-A",
            "platform": "Windows",
            "location": "三楼实验室 A 台",
        })
        assert hb["ok"] is True
        node = s.get(WireLogNode, p["node_id"])
        cfg = node.config_json or {}
        assert cfg.get("advertise_host") == "203.0.113.10"
        assert cfg.get("console_url") == "http://203.0.113.10:8780/"
        assert cfg.get("tcp_base_port") == 9100
        assert cfg.get("tcp_port_count") == 4
        assert cfg.get("machine_name") == "desk-A"
        assert cfg.get("platform") == "Windows"
        assert cfg.get("location") == "三楼实验室 A 台"
        # 旧键保留
        assert cfg.get("http_port") == 8780
        assert cfg.get("console_host") == "127.0.0.1"
        assert cfg.get("keepalive_enabled") is True
    finally:
        s.close()


def test_register_heartbeat_location_string_roundtrip(db):
    """0.54.34：location 字符串存取往返；超长截断；缺失保留。"""
    s = _session(db)
    try:
        p = _prov(s, "loc-str")
        comres.register(s, p["node_token"], {
            "node_id": p["node_id"], "local_ip": "10.9.50.9",
            "location": "机柜-B3",
            "ports": [{"com": "COM1", "endpoint": "tcp://10.9.50.9:9101",
                       "health_state": "online"}],
        })
        node = s.get(WireLogNode, p["node_id"])
        assert (node.config_json or {}).get("location") == "机柜-B3"
        detail = wirelog.get_node(s, p["node_id"])
        assert detail["location"]["location"] == "机柜-B3"
        hit = next(x for x in wirelog.list_nodes(s) if x["node_id"] == p["node_id"])
        assert hit["location"] == "机柜-B3"

        # 超长截断至 64
        long_loc = "L" * 80
        comres.heartbeat(s, p["node_token"], {
            "node_id": p["node_id"],
            "location": long_loc,
        })
        node = s.get(WireLogNode, p["node_id"])
        assert (node.config_json or {}).get("location") == "L" * 64

        # 心跳缺 location → 保留
        comres.heartbeat(s, p["node_token"], {
            "node_id": p["node_id"], "local_ip": "10.9.50.9",
        })
        node = s.get(WireLogNode, p["node_id"])
        assert (node.config_json or {}).get("location") == "L" * 64
    finally:
        s.close()


def test_heartbeat_missing_location_fields_preserves_existing(db):
    s = _session(db)
    try:
        p = _prov(s, "loc-keep")
        comres.register(s, p["node_token"], {
            "node_id": p["node_id"], "local_ip": "10.9.50.2",
            "advertise_host": "198.51.100.7",
            "console_url": "http://198.51.100.7:8780/",
            "tcp_base_port": 9200,
            "tcp_port_count": 2,
            "platform": "Linux",
            "ports": [{"com": "COM1", "endpoint": "tcp://10.9.50.2:9201",
                       "health_state": "online"}],
        })
        # 缺字段心跳不报错、不清空
        hb = comres.heartbeat(s, p["node_token"], {
            "node_id": p["node_id"],
            "local_ip": "10.9.50.2",
        })
        assert hb["ok"] is True
        node = s.get(WireLogNode, p["node_id"])
        cfg = node.config_json or {}
        assert cfg.get("advertise_host") == "198.51.100.7"
        assert cfg.get("console_url") == "http://198.51.100.7:8780/"
        assert cfg.get("tcp_base_port") == 9200
        assert cfg.get("tcp_port_count") == 2
        assert cfg.get("platform") == "Linux"
    finally:
        s.close()


def test_get_node_location_console_url_effective_from_advertise(db):
    s = _session(db)
    try:
        p = _prov(s, "loc-eff")
        comres.register(s, p["node_token"], {
            "node_id": p["node_id"], "local_ip": "10.9.50.3",
            "config": {"http_port": 8780},
            "advertise_host": "192.0.2.55",
            "ports": [{"com": "COM1", "endpoint": "tcp://10.9.50.3:9301",
                       "health_state": "online"}],
        })
        detail = wirelog.get_node(s, p["node_id"])
        loc = detail["location"]
        assert loc["location"] is None  # 旧客户端未报物理位置
        assert loc["machine_name"] == "loc-eff"
        assert loc["ip"] == "10.9.50.3"
        assert loc["advertise_host"] == "192.0.2.55"
        assert loc["console_url"] is None
        assert loc["console_url_effective"] == "http://192.0.2.55:8780/"
        assert loc["platform"] is None
        assert loc["reported_at"] is not None
    finally:
        s.close()


def test_list_nodes_includes_location_columns(db):
    s = _session(db)
    try:
        p = _prov(s, "loc-list")
        comres.register(s, p["node_token"], {
            "node_id": p["node_id"], "local_ip": "10.9.50.4",
            "advertise_host": "203.0.113.44",
            "console_url": "http://203.0.113.44:8780/",
            "location": "302-R2",
            "config": {"http_port": 8780},
            "ports": [{"com": "COM1", "endpoint": "tcp://10.9.50.4:9401",
                       "health_state": "online"}],
        })
        rows = wirelog.list_nodes(s)
        hit = next(x for x in rows if x["node_id"] == p["node_id"])
        assert hit["advertise_host"] == "203.0.113.44"
        assert hit["console_url"] == "http://203.0.113.44:8780/"
        assert hit["http_port"] == 8780
        assert hit["console_url_effective"] == "http://203.0.113.44:8780/"
        assert hit["location"] == "302-R2"
    finally:
        s.close()


def test_list_resources_includes_node_location(db):
    s = _session(db)
    try:
        p = _prov(s, "loc-res")
        # 授权：开放登记兼容，无申请视为可入池；需 online 端口
        comres.register(s, p["node_token"], {
            "node_id": p["node_id"], "local_ip": "10.9.50.8",
            "location": "台架-7",
            "ports": [{"com": "COM3", "endpoint": "tcp://10.9.50.8:9503",
                       "health_state": "online"}],
        })
        data = comres.list_resources(s)
        pool = data["pool"] + data["allocated"] + data["bound"]
        hit = next(x for x in pool if x["node_id"] == p["node_id"])
        assert hit["location"] == "台架-7"
    finally:
        s.close()
