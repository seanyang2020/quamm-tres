"""1.2.4：节点展示版本优先 client_app_version，回退 sw_version。"""
from __future__ import annotations

import pytest

from app.domain import wirelog
from app.migrations import migrate
from app.models import WireLogNode


@pytest.fixture
def session(db):
    s = db.session()
    migrate(s)
    yield s
    s.close()


def test_display_falls_back_to_sw_version(session):
    p = wirelog.provision_host(session, display_name="ver-sw", operator="t")
    n = session.get(WireLogNode, p["node_id"])
    n.sw_version = "elsb-registrar/0.2.0"
    n.client_app_version = None
    session.commit()
    assert wirelog.node_display_client_version(n) == "elsb-registrar/0.2.0"
    brief = wirelog._node_brief(session, n)
    assert brief["display_client_version"] == "elsb-registrar/0.2.0"


def test_display_prefers_client_app_version(session):
    p = wirelog.provision_host(session, display_name="ver-app", operator="t")
    n = session.get(WireLogNode, p["node_id"])
    n.sw_version = "elsb-registrar/0.2.0"
    n.client_app_version = "1.2.6"
    session.commit()
    assert wirelog.node_display_client_version(n) == "1.2.6"
    brief = wirelog._node_brief(session, n)
    assert brief["display_client_version"] == "1.2.6"
    assert brief["client_app_version"] == "1.2.6"
    assert brief["sw_version"] == "elsb-registrar/0.2.0"
