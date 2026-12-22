import pytest

from app import db_source
from app.domain import qm10xd
from app.domain.catalog import DomainError
from app.models import ProductType


def test_versions_share_only_on_configured_hosts():
    for unc in [
        r"\\db.example.test\versions\framex\framex-DB",
        "smb://db.example.test/versions/framex/framex-DB",
    ]:
        assert (
            db_source.normalize_project_spec(unc)["project_url"]
            == "http://db.example.test/framex/framex-DB/"
        )
    for path in [
        "http://db.example.test/versions/dev/",
        "smb://other.test/versions/dev",
    ]:
        assert db_source.normalize_project_spec(path)["project_url"].endswith(
            "/versions/dev/"
        )


def test_jenkins_candidates_are_explicit(monkeypatch):
    product = ProductType(type_code="framex", db_project_name="framex-DB")
    rows = [
        "CURRENT_J1072_huwen.tar.gz",
        "CURRENT_J1072_qm.tar.gz",
        "CURRENT_J1071_qm.tar.gz",
        "../CURRENT_qm.tar.gz",
    ]
    sha = "ab" * 32

    def sums(url):
        assert url.endswith("/framex-DB/1072/SHA256SUMS")
        return "\n".join(sha + "  " + name for name in rows)

    monkeypatch.setattr(qm10xd.flash, "_http_get", sums)
    assert [p["name"] for p in qm10xd.packages(product, "1072")] == rows[:2]
    product.feature_filter = "_qm"
    assert [p["name"] for p in qm10xd.packages(product, "1072")] == rows[1:2]
    for value in ["../", "latest", "1072/x"]:
        with pytest.raises(DomainError):
            qm10xd.packages(product, value)


def test_hints_match_only_verified_profile():
    channel = dict(
        baud=115200,
        capabilities=dict(
            provider="deskserialhub",
            live_baudrate=True,
            modem=dict(protocols=["xmodem1k"]),
        ),
    )
    assert qm10xd.hint("framex", channel)
    assert not qm10xd.hint("other", channel)
    assert not qm10xd.hint("framex", dict(channel, baud=921600))
    assert not qm10xd.hint("framex", dict(channel, capabilities={}))
