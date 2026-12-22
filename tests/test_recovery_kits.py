import hashlib
import io
from urllib.error import HTTPError
import zipfile

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.api import recovery_router
from app.domain import qm10xd, recovery_kits
from app.domain.catalog import DomainError
from app.models import ProductType

CHANNEL = dict(
    baud=115200,
    capabilities=dict(
        provider="deskserialhub", live_baudrate=True, modem=dict(protocols=["xmodem1k"])
    ),
)


def test_study_lv_requires_exact_fingerprint():
    for config in (
        None,
        "project_study_baowei_release_defconfig",
        "project_studypilot_defconfig",
    ):
        assert not qm10xd.hint("study_lv", CHANNEL, config)
    plan = qm10xd.hint("study_lv", CHANNEL, "project_study_lv_debug_defconfig")
    assert plan["tool"] == "res_qm10xv_recovery"
    assert plan["write_partitions"] == ["boot", "system", "rootfs"]
    assert plan["validation"] == "offline"
    bw = "project_study_baowei_debug_defconfig"
    assert qm10xd.hint("study_lv", CHANNEL, bw)["defconfig"] == bw


@pytest.mark.parametrize("family", recovery_kits.FAMILIES)
def test_kit_requires_valid_credential_and_matches_hint(family, monkeypatch):
    api = FastAPI()
    api.include_router(recovery_router.router, prefix="/api")
    api.dependency_overrides[recovery_router.get_session] = lambda: object()
    client = TestClient(api)
    meta = recovery_kits.metadata(family)
    assert client.get(meta["download_path"]).status_code == 401
    monkeypatch.setattr(recovery_router, "resolve_token", lambda session, token: token)
    response = client.get(
        meta["download_path"], headers={"Authorization": "Bearer test"}
    )
    assert response.status_code == 200
    assert hashlib.sha256(response.content).hexdigest() == meta["sha256"]
    with zipfile.ZipFile(io.BytesIO(response.content)) as z:
        files = {p.split("/")[1] for p in z.namelist()}
        assert {
            meta["entrypoint"],
            "README.md",
            "transport.py",
            family + "_uboot_preload.bin",
        } <= files
        assert len([f for f in files if f.endswith(".bin")]) == 1
        assert z.testzip() is None
    assert client.get(meta["download_path"].replace(family, "other")).status_code == 404


def test_missing_digest_only_on_xv_404(monkeypatch):
    def missing(url):
        raise HTTPError(url, 404, "missing", {}, None)

    monkeypatch.setattr(qm10xd.flash, "_http_get", missing)
    monkeypatch.setattr(
        qm10xd.db_source,
        "list_packages",
        lambda *a: [
            dict(name=n)
            for n in (
                "CURRENT-build_J201_261219.tar.gz",
                "CURRENT-build_J211_261219.tar.gz",
                "../CURRENT-build_J201_261219.tar.gz",
            )
        ],
    )
    prod = ProductType(type_code="study_lv", db_project_name="study-lv-DB")
    (row,) = qm10xd.packages(prod, "201")
    assert row["sha256"] is None and row["requires_sha256"]
    prod.type_code = "framex"
    with pytest.raises(DomainError):
        qm10xd.packages(prod, "201")
