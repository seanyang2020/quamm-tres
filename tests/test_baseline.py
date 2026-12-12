"""v1.2.15 固件基线：Daily 解析 / 别名 / judge 五态 / Android 人工标注。"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.domain import baseline
from app.models import Device, FirmwareBaseline
from app.utils import utcnow


PROJECTS_HTML = """
<html><body><pre>
<a href="../">../</a>
<a href="framex/">framex/</a>                                   03-Dec-2026 09:51       -
<a href="qm10xv_evb/">qm10xv_evb/</a>                           03-Dec-2026 09:51       -
<a href="orphan_proj/">orphan_proj/</a>                         01-Jan-2026 00:00       -
<a href="nxf7/">nxf7/</a>                                       03-Dec-2026 09:51       -
</pre></body></html>
"""

FRAMEX_DIRS_HTML = """
<html><body><pre>
<a href="../">../</a>
<a href="960/">960/</a>                                               24-Nov-2026 07:18       -
<a href="961/">961/</a>                                               24-Nov-2026 11:01       -
<a href="968/">968/</a>                                               26-Nov-2026 01:05       -
<a href="969/">969/</a>                                               26-Nov-2026 07:05       -
<a href="notes/">notes/</a>                                             01-Jan-2026 00:00       -
</pre></body></html>
"""

FRAMEX_969_HTML = """
<html><body><pre>
<a href="../">../</a>
<a href="build_logs/">build_logs/</a>                                        26-Nov-2026 07:05       -
<a href="CURRENT-build_J969_261126.tar.gz">CURRENT-build_J969_261126.tar.gz</a>                   26-Nov-2026 07:05     84M
<a href="changelist.txt">changelist.txt</a>                                     26-Nov-2026 07:05       0
</pre></body></html>
"""

EVB_DIRS_HTML = """
<html><body><pre>
<a href="10/">10/</a>   01-Jan-2026 10:00       -
<a href="12/">12/</a>   02-Jan-2026 10:00       -
</pre></body></html>
"""

EVB_12_HTML = """
<html><body><pre>
<a href="CURRENT-build_J12_260102.tar.gz">CURRENT-build_J12_260102.tar.gz</a>  02-Jan-2026 10:00  1M
</pre></body></html>
"""

NXF7_DIRS = """
<html><body><pre>
<a href="5/">5/</a>   01-Jan-2026 10:00       -
</pre></body></html>
"""

NXF7_5 = """
<html><body><pre>
<a href="CURRENT-build_J5_260101.tar.gz">CURRENT-build_J5_260101.tar.gz</a>  01-Jan-2026 10:00  1M
</pre></body></html>
"""

ORPHAN_DIRS = """
<html><body><pre>
<a href="1/">1/</a>   01-Jan-2026 10:00       -
</pre></body></html>
"""

ORPHAN_1 = """
<html><body><pre>
<a href="CURRENT-build_J1_260101.tar.gz">CURRENT-build_J1_260101.tar.gz</a>  01-Jan-2026 10:00  1M
</pre></body></html>
"""


def _http_router(url, timeout=8):
    u = url.rstrip("/") + "/"
    if u.endswith("/Daily/XOS/"):
        return PROJECTS_HTML
    if "/framex/" in u and u.rstrip("/").endswith("framex"):
        return FRAMEX_DIRS_HTML
    if "/framex/969/" in u or u.rstrip("/").endswith("969"):
        return FRAMEX_969_HTML
    if "/qm10xv_evb/" in u and u.rstrip("/").endswith("qm10xv_evb"):
        return EVB_DIRS_HTML
    if "/qm10xv_evb/12/" in u or ( "/qm10xv_evb/" in u and u.rstrip("/").endswith("12")):
        return EVB_12_HTML
    if "/nxf7/" in u and u.rstrip("/").endswith("nxf7"):
        return NXF7_DIRS
    if "/nxf7/5/" in u or ("/nxf7/" in u and u.rstrip("/").endswith("5")):
        return NXF7_5
    if "/orphan_proj/" in u and u.rstrip("/").endswith("orphan_proj"):
        return ORPHAN_DIRS
    if "/orphan_proj/1/" in u or ("/orphan_proj/" in u and u.rstrip("/").endswith("1")):
        return ORPHAN_1
    raise AssertionError(f"unexpected url: {url}")


def test_list_daily_projects(monkeypatch):
    monkeypatch.setattr(baseline, "_http_get", _http_router)
    projects = baseline.list_daily_projects("http://daily.test/Daily/XOS/")
    assert "framex" in projects
    assert projects["framex"] == "03-Dec-2026 09:51"
    assert "qm10xv_evb" in projects
    assert "orphan_proj" in projects


def test_latest_build_picks_max_seq_and_tar_tag(monkeypatch):
    monkeypatch.setattr(baseline, "_http_get", _http_router)
    build = baseline.latest_build("http://daily.test/Daily/XOS/", "framex")
    assert build is not None
    assert build["seq"] == 969
    assert build["tag"] == "J969_261126"
    assert build["url"].endswith("/framex/969/")


def test_latest_build_skips_empty_max_seq(monkeypatch):
    """最大序号目录无 tar 时，在最近 10 个内向下找。"""
    pages = {
        "http://daily.test/Daily/XOS/liteIPC/": """
            <a href="105/">105/</a>  01-Jan-2026 10:00
            <a href="106/">106/</a>  02-Jan-2026 10:00
        """,
        "http://daily.test/Daily/XOS/liteIPC/106/": "<html>no tar</html>",
        "http://daily.test/Daily/XOS/liteIPC/105/": """
            <a href="CURRENT-build_liteIPC_J105_260101.tar.gz">CURRENT-build_liteIPC_J105_260101.tar.gz</a>
              01-Jan-2026 10:00  1M
        """,
    }

    def fake(url, timeout=8):
        key = url if url.endswith("/") else url + "/"
        for k, v in pages.items():
            if key.rstrip("/") == k.rstrip("/"):
                return v
        raise AssertionError(url)

    monkeypatch.setattr(baseline, "_http_get", fake)
    build = baseline.latest_build("http://daily.test/Daily/XOS/", "liteIPC")
    assert build["seq"] == 105
    assert build["tag"] == "liteIPC_J105_260101"


def test_refresh_alias_and_unmatched(db, monkeypatch):
    monkeypatch.setattr(baseline, "_http_get", _http_router)
    session = db.session()
    try:
        # 库内 family：framex / qm10xv_full / nxf7e（无 orphan）
        session.add(
            Device(
                device_id="d_framex",
                display_name="fx",
                model_class="QM102V",
                owner="t@t.com",
                status="available",
                health_level="L3",
                os_kind="linux_xos",
                project_name="framex",
                fw_family_label="XOS·framex",
                created_at=utcnow(),
            )
        )
        session.add(
            Device(
                device_id="d_qm",
                display_name="qm",
                model_class="QM10XD",
                owner="t@t.com",
                status="available",
                health_level="L3",
                os_kind="linux_xos",
                project_name="qm10xv_full",
                fw_family_label="XOS·qm10xv_full",
                created_at=utcnow(),
            )
        )
        session.add(
            Device(
                device_id="d_nx",
                display_name="nx",
                model_class="QM108H",
                owner="t@t.com",
                status="available",
                health_level="L3",
                os_kind="linux_xos",
                project_name="nxf7e",
                fw_family_label="XOS·nxf7e",
                created_at=utcnow(),
            )
        )
        session.commit()

        report = baseline.refresh_xos_baselines(
            session, "http://daily.test/Daily/XOS/", updated_by="test"
        )
        updated_names = {u["project"] for u in report["updated"]}
        assert "framex" in updated_names
        assert "qm10xv_evb" in updated_names
        assert "nxf7" in updated_names
        assert "orphan_proj" in report["unmatched_projects"]

        # 别名命中
        by_proj = {u["project"]: u for u in report["updated"]}
        assert "qm10xv_full" in by_proj["qm10xv_evb"]["families"]
        assert "nxf7e" in by_proj["nxf7"]["families"]
        assert "framex" in by_proj["framex"]["families"]

        row = (
            session.query(FirmwareBaseline)
            .filter_by(scope="xos_project", scope_key="framex")
            .one()
        )
        assert row.baseline_tag == "J969_261126"
        assert row.baseline_seq == 969
        assert row.source == "daily_xos"
    finally:
        session.close()


def _mk_dev(**kwargs):
    defaults = dict(
        device_id="d1",
        os_kind="linux_xos",
        os_version=None,
        fw_build_id=None,
        firmware_version=None,
        build_config=None,
        model_class=None,
        project_name=None,
        eng_config=None,
        fw_family_label=None,
    )
    defaults.update(kwargs)
    return SimpleNamespace(**defaults)


def test_judge_xos_five_states():
    bl = SimpleNamespace(
        enabled=True,
        scope="xos_project",
        baseline_tag="J969_261126",
        baseline_seq=969,
    )
    # latest
    r = baseline.judge(_mk_dev(os_version="V1.00.00.969"), bl)
    assert r["verdict"] == "latest"
    assert r["delta"] == 0
    # behind
    r = baseline.judge(_mk_dev(os_version="V1.00.00.951"), bl)
    assert r["verdict"] == "behind"
    assert r["delta"] == 18
    # ahead
    r = baseline.judge(_mk_dev(fw_build_id="build-J980"), bl)
    assert r["verdict"] == "ahead"
    assert r["delta"] == 11
    # unparsable
    r = baseline.judge(_mk_dev(os_version="unknown-build"), bl)
    assert r["verdict"] == "unparsable"
    # no_baseline
    r = baseline.judge(_mk_dev(os_version="V1.00.00.969"), None)
    assert r["verdict"] == "no_baseline"


def test_judge_android_match_drift():
    bl = SimpleNamespace(
        enabled=True,
        scope="product_type",
        baseline_tag="AP3A.240905.015.A2",
        baseline_seq=None,
    )
    # match via build_id
    d = _mk_dev(
        os_kind="android",
        os_version="14",
        build_config='{"build_id":"AP3A.240905.015.A2","incremental":"x"}',
    )
    r = baseline.judge(d, bl)
    assert r["verdict"] == "match"
    # drift
    d2 = _mk_dev(
        os_kind="android",
        os_version="14",
        build_config='{"build_id":"OTHER","incremental":"y"}',
    )
    r2 = baseline.judge(d2, bl)
    assert r2["verdict"] == "drift"


def test_resolve_baseline_alias(db, monkeypatch):
    monkeypatch.setattr(baseline, "_http_get", _http_router)
    session = db.session()
    try:
        session.add(
            Device(
                device_id="d_qm2",
                display_name="qm",
                model_class="QM10XD",
                owner="t@t.com",
                status="available",
                health_level="L3",
                os_kind="linux_xos",
                project_name="qm10xv_full",
                fw_family_label="XOS·qm10xv_full",
                os_version="V1.00.00.10",
                created_at=utcnow(),
            )
        )
        session.commit()
        baseline.refresh_xos_baselines(
            session, "http://daily.test/Daily/XOS/", only_projects=["qm10xv_evb"]
        )
        d = session.get(Device, "d_qm2")
        bl = baseline.resolve_baseline(session, d)
        assert bl is not None
        assert bl.scope_key == "qm10xv_evb"
        assert bl.baseline_seq == 12
        j = baseline.judge(d, bl)
        assert j["verdict"] == "behind"
        assert j["delta"] == 2
    finally:
        session.close()


def test_manual_android_upsert(db):
    session = db.session()
    try:
        row = baseline.upsert_manual_baseline(
            session,
            product_type="QM102V",
            baseline_tag="AP3A.240905.015.A2",
            note="比对 build_id",
            updated_by="admin@t.com",
        )
        assert row.scope == "product_type"
        assert row.source == "manual"
        d = _mk_dev(
            os_kind="android",
            model_class="QM102V",
            build_config='{"build_id":"AP3A.240905.015.A2"}',
        )
        # resolve needs a real Device ORM for model_class lookup path —
        # exercise judge directly here; resolve tested via index
        index = baseline.load_baseline_index(session)
        assert ("product_type", "QM102V") in index
        j = baseline.judge(d, index[("product_type", "QM102V")])
        assert j["verdict"] == "match"
    finally:
        session.close()


def test_check_device_includes_baseline(db, monkeypatch):
    from app.domain import consistency

    monkeypatch.setattr(baseline, "_http_get", _http_router)
    session = db.session()
    try:
        session.add(
            Device(
                device_id="d_chk",
                display_name="fx",
                model_class="QM102V",
                owner="t@t.com",
                status="available",
                health_level="L3",
                os_kind="linux_xos",
                project_name="framex",
                fw_family_label="XOS·framex",
                os_version="V1.00.00.951",
                created_at=utcnow(),
            )
        )
        session.commit()
        baseline.refresh_xos_baselines(
            session, "http://daily.test/Daily/XOS/", only_projects=["framex"]
        )
        d = session.get(Device, "d_chk")
        cfg = consistency.check_device(session, d)
        assert "baseline" in cfg
        assert cfg["baseline"]["verdict"] == "behind"
        assert cfg["baseline"]["delta"] == 18
        assert cfg["baseline"]["baseline_tag"] == "J969_261126"
    finally:
        session.close()
