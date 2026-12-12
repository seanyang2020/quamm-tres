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
    # ahead（必须有 4 段，旧版 "build-J980" 末尾截取已废弃）
    r = baseline.judge(_mk_dev(os_version="V1.00.00.980"), bl)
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


# ---- v1.2.15.1：版本线对齐 + family→project 归属修正 ----

def test_extract_xos_seq_strict_shape():
    # 不足 4 段 → None
    for ver in ("V1.00.00", "2.0.3", "1.0.0", "unknown-build", ""):
        assert baseline.extract_xos_seq(_mk_dev(os_version=ver)) == (None, None)
    # 4 段 + V 前缀 + 前导零归一化
    assert baseline.extract_xos_seq(_mk_dev(os_version="2.0.3.117")) == ("2.0.3", 117)
    assert baseline.extract_xos_seq(_mk_dev(os_version="V1.00.00.951")) == ("1.0.0", 951)
    assert baseline.extract_xos_seq(_mk_dev(os_version="V01.002.0003.0042")) == ("1.2.3", 42)
    # 字段回退：os_version 无法解析时依次试 fw_build_id / firmware_version
    assert baseline.extract_xos_seq(
        _mk_dev(os_version="", fw_build_id="2.0.5.10.369")
    ) == ("2.0.5.10", 369)
    assert baseline.extract_xos_seq(
        _mk_dev(os_version="", fw_build_id="", firmware_version="V1.00.00.42")
    ) == ("1.0.0", 42)
    # 全部取不到 → None
    assert baseline.extract_xos_seq(_mk_dev()) == (None, None)


def test_parse_baseline_tag_lines_and_seqs():
    assert baseline.parse_baseline_tag("J969_261126") == (None, 969)
    assert baseline.parse_baseline_tag("V2.0.5.10_J369_260729") == ("2.0.5.10", 369)
    assert baseline.parse_baseline_tag("2.0.3.30_J137_261126") == ("2.0.3.30", 137)
    assert baseline.parse_baseline_tag("liteIPC_J98_260820") == (None, 98)
    assert baseline.parse_baseline_tag("J179_261126_800x480") == (None, 179)
    assert baseline.parse_baseline_tag("") == (None, None)


def _xos_bl(tag, seq):
    return SimpleNamespace(
        enabled=True, scope="xos_project", baseline_tag=tag, baseline_seq=seq
    )


def test_judge_version_line_alignment_table():
    """10.25 真库实测的 6 行错误比较，逐条覆盖。"""
    esl2 = _xos_bl("V2.0.5.10_J369_260729", 369)
    r = baseline.judge(_mk_dev(os_version="2.0.3.117"), esl2)
    assert r["verdict"] == "different_line"
    assert r["delta"] is None
    assert r["device_line"] == "2.0.3" and r["baseline_line"] == "2.0.5.10"

    r = baseline.judge(_mk_dev(os_version="2.0.3"), _xos_bl("V2.0.5.10_J369", 369))
    assert r["verdict"] == "unparsable"

    r = baseline.judge(_mk_dev(os_version="1.0.0"), _xos_bl("J179_261126_800x480", 179))
    assert r["verdict"] == "unparsable"

    framex = _xos_bl("J969_261126", 969)
    r = baseline.judge(_mk_dev(os_version="V1.00.00"), framex)
    assert r["verdict"] == "unparsable"

    r = baseline.judge(_mk_dev(os_version="V1.00.00.42"), framex)
    assert r["verdict"] == "behind"
    assert r["delta"] == 927

    r = baseline.judge(_mk_dev(os_version="", fw_build_id="", firmware_version=""), framex)
    assert r["verdict"] == "unparsable"


def test_judge_line_present_vs_baseline_without_line_compares_seq():
    """framex 设备 V1.00.00.x vs J969：基线无版本线，允许比构建号。"""
    r = baseline.judge(_mk_dev(os_version="V1.00.00.42"), _xos_bl("J969_261126", 969))
    assert r["verdict"] == "behind"
    assert r["delta"] == 927


def test_family_project_token_keeps_suffix():
    assert baseline._family_project_token("XOS·esl2") == "esl2"
    assert baseline._family_project_token("XOS·esl2_hk") == "esl2_hk"
    assert baseline._family_project_token("XOS·framex_106D") == "framex_106D"
    assert baseline._family_project_token("XOS·esl2_hk-V03") == "esl2_hk"


def test_families_for_daily_project_strict_no_prefix():
    fams = {"esl2", "esl2_hk", "framex", "framex_106D", "liteIPC-nor4m"}
    assert baseline.families_for_daily_project("esl2", fams) == ["esl2"]
    assert baseline.families_for_daily_project("esl2_hk", fams) == ["esl2_hk"]
    assert baseline.families_for_daily_project("framex", fams) == ["framex"]
    # 后缀 family 不反向命中短 Daily 名
    assert baseline.families_for_daily_project("framex", {"framex_106D"}) == []
    assert baseline.families_for_daily_project("esl2", {"esl2_hk"}) == []
    assert baseline.families_for_daily_project("liteIPC", fams) == []
    # framex_106D 若恰为 Daily 目录名则等值命中；真库无该目录 → resolve 为 no_baseline


def test_collect_family_projects_no_head_split(db):
    session = db.session()
    try:
        session.add(
            Device(
                device_id="d_fam",
                display_name="hk",
                model_class="QM108H",
                owner="t@t.com",
                status="available",
                health_level="L3",
                os_kind="linux_xos",
                fw_family_label="XOS·esl2_hk",
                created_at=utcnow(),
            )
        )
        session.commit()
        fams = baseline.collect_family_projects(session)
        assert "esl2_hk" in fams
        assert "esl2" not in fams
    finally:
        session.close()


def test_resolve_baseline_family_suffix_no_prefix_leak(db):
    session = db.session()
    try:
        for key, tag, seq in (
            ("esl2", "V2.0.5.10_J369_260729", 369),
            ("esl2_hk", "2.0.3.30_J137_261126", 137),
            ("framex", "J969_261126", 969),
        ):
            session.add(
                FirmwareBaseline(
                    scope="xos_project", scope_key=key, baseline_tag=tag,
                    baseline_seq=seq, source="daily_xos", enabled=True,
                    updated_at=utcnow(),
                )
            )
        session.add(
            Device(
                device_id="d_hk", display_name="hk", model_class="QM108H",
                owner="t@t.com", status="available", health_level="L3",
                os_kind="linux_xos", fw_family_label="XOS·esl2_hk",
                project_name="esl2",  # 真库中 eng_config/project_name 是父项目，不能覆盖 label
                eng_config='{"build_info":{"project":"esl2"}}',
                created_at=utcnow(),
            )
        )
        session.add(
            Device(
                device_id="d_106d", display_name="106d", model_class="QM108H",
                owner="t@t.com", status="available", health_level="L3",
                os_kind="linux_xos", fw_family_label="XOS·framex_106D",
                project_name="framex", eng_config='{"build_info":{"project":"framex"}}',
                created_at=utcnow(),
            )
        )
        session.commit()
        hk = session.get(Device, "d_hk")
        hk_bl = baseline.resolve_baseline(session, hk)
        assert hk_bl is not None and hk_bl.scope_key == "esl2_hk"
        d106 = session.get(Device, "d_106d")
        assert baseline.resolve_baseline(session, d106) is None
    finally:
        session.close()
