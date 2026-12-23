"""设备中心手动绑定 WireLog 串口：前端入口与确认契约。"""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP_VUE = ROOT / "web" / "src" / "App.vue"
HELPER = ROOT / "web" / "src" / "wirelogAssociation.js"


def test_device_center_admin_association_entry():
    text = APP_VUE.read_text(encoding="utf-8")
    assert "openWirelogAssociation" in text
    assert "canManageWirelogAssociation" in text
    assert "/api/wirelog/association-options?device_id=" in text
    assert "/api/wirelog/nodes/' + row.node_id + '/bind" in text
    assert "associationBindBody" in text
    assert "设备在租，不能改绑" in text
    assert "当前归属" in text
    assert "匹配依据" in text


def test_association_helper_requires_explicit_confirm():
    text = HELPER.read_text(encoding="utf-8")
    assert "confirm: true" in text
    assert "expected_device_id" in text
    assert "expected_usb" in text
    assert "unbind:" in text
    assert "设备在租，不能改绑" in text
