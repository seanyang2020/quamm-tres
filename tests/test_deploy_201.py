from pathlib import Path
import subprocess
import sys
import zipfile

import pytest

from scripts import deploy_201 as deploy


@pytest.fixture
def host(tmp_path, monkeypatch):
    old = tmp_path / "releases/1.0.0"
    stage = tmp_path / "upload"
    for directory, version in ((old, "1.0.0"), (stage, "1.0.1")):
        directory.mkdir(parents=True)
        (directory / "VERSION").write_text(version)
    (tmp_path / "current").symlink_to(old)
    monkeypatch.setattr(deploy.os, "chown", lambda *args: None)
    monkeypatch.setattr(deploy, "dependencies", lambda *args: None)
    monkeypatch.setattr(deploy.time, "sleep", lambda _: None)
    return tmp_path, stage, old


def test_sync_then_activate(host, monkeypatch):
    root, stage, old = host
    calls = []
    monkeypatch.setattr(deploy.subprocess, "run", lambda *a, **kw: calls.append("restart"))
    monkeypatch.setattr(deploy.releases, "assert_active", lambda r, v: (100, 101))
    monkeypatch.setattr(deploy.releases, "prune", lambda r, v: calls.append("prune"))
    deploy.deploy(root, stage, "1.0.1", "sync", False, "")
    assert (root / "current").resolve() == old
    assert not calls
    deploy.deploy(root, stage, "1.0.1", "activate", False, "")
    assert (root / "current").resolve().name == "1.0.1"
    assert calls == ["restart", "prune"]


@pytest.mark.parametrize("mode", ["preflight", "activate"])
def test_preflight_never_switches(host, monkeypatch, mode):
    root, stage, old = host
    if mode == "activate":
        def missing(*args):
            raise RuntimeError("missing dependency")
        monkeypatch.setattr(deploy, "dependencies", missing)
        with pytest.raises(RuntimeError, match="missing dependency"):
            deploy.deploy(root, stage, "1.0.1", mode, False, "")
    else:
        deploy.deploy(root, stage, "1.0.1", mode, False, "")
    assert (root / "current").resolve() == old
    assert list(old.parent.iterdir()) == [old]


@pytest.mark.parametrize("fault", ["restart", "worker", "health", "public", "rollback"])
def test_failure_restores_previous_code_and_checks_it(host, monkeypatch, fault):
    root, stage, old = host
    starts, checked = [], []
    current = root / "current"

    def restart(cmd, **kwargs):
        starts.append(current.resolve().name)
        assert cmd[-2:] == ["quamm-tres", "quamm-worker"]
        if fault == "restart" and len(starts) == 1:
            raise subprocess.CalledProcessError(1, cmd)

    def check(r, version):
        checked.append(version)
        if fault == "rollback" or (version != old.name and fault == "health"):
            raise RuntimeError("wrong version")
        if version != old.name and fault == "worker":
            raise subprocess.CalledProcessError(3, "systemctl")
        return (1, 2)

    def smoke(base):
        if current.resolve() != old and fault == "public":
            raise OSError("HTTP 503")

    monkeypatch.setattr(deploy.time, "monotonic", iter(range(0, 2000, 20)).__next__)
    monkeypatch.setattr(deploy.subprocess, "run", restart)
    monkeypatch.setattr(deploy.releases, "assert_active", check)
    monkeypatch.setattr(deploy.releases, "prune", lambda *a: pytest.fail("pruned"))
    monkeypatch.setattr(deploy, "smoke", smoke)
    with pytest.raises((RuntimeError, subprocess.CalledProcessError)) as failure:
        deploy.deploy(root, stage, "1.0.1", "activate", False, "http://example.test/")
    assert ("回滚验收失败" in str(failure.value)) == (fault == "rollback")
    assert starts == ["1.0.1", "1.0.0"]
    assert current.resolve() == old and checked[-1] == old.name


def test_missing_wheel_installed_only_in_release(tmp_path, monkeypatch):
    folder = tmp_path / "candidate"
    (folder / "app/workers").mkdir(parents=True)
    (folder / "app/__init__.py").touch()
    (folder / "app/main.py").write_text("import tres_test_dep")
    (folder / "app/workers/main.py").touch()
    (folder / "requirements.txt").write_text("tres-test-dep==1.0")
    info = "tres_test_dep-1.0.dist-info/"
    with zipfile.ZipFile(tmp_path / "tres_test_dep-1.0-py3-none-any.whl", "w") as whl:
        whl.writestr("tres_test_dep.py", "VALUE = 1")
        whl.writestr(info + "METADATA", "Metadata-Version: 2.1\nName: tres-test-dep\nVersion: 1.0\n")
        whl.writestr(info + "WHEEL", "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
        whl.writestr(info + "RECORD", "tres_test_dep.py,,\n")
    monkeypatch.setenv("PIP_NO_INDEX", "1")
    monkeypatch.setenv("PIP_FIND_LINKS", str(tmp_path))
    monkeypatch.delenv("PYTHONPATH", raising=False)
    monkeypatch.setattr(deploy.shutil, "chown", lambda *a, **kw: None)

    run = subprocess.run

    def local(cmd, **kwargs):
        assert cmd[:4] == ["runuser", "-u", "quamm", "--"]
        return run([sys.executable, *cmd[5:]], **kwargs)

    monkeypatch.setattr(deploy.subprocess, "run", local)
    deploy.dependencies(tmp_path, folder, True)
    assert (folder / "tres_test_dep.py").is_file()
    deploy.runtime(tmp_path, tmp_path, "-c", "import importlib.util as u; assert not u.find_spec('tres_test_dep')")
    (folder / "app/workers/main.py").write_text("import missing_worker_dep")
    with pytest.raises(subprocess.CalledProcessError):
        deploy.dependencies(tmp_path, folder, False)


def test_qrcode_is_runtime_dependency():
    root = Path(__file__).resolve().parents[1]
    for manifest in ("requirements.txt", "requirements.lock"):
        assert "qrcode==8.2" in (root / manifest).read_text().splitlines()


@pytest.mark.parametrize("status,payload", [
    (503, b'{"status":"ok","version":"1.0.0"}'),
    (200, b'{"status":"ok","version":"0.9.9"}'),
    (200, b'{"status":"error","version":"1.0.0"}'),
    (200, b'not json'),
])
def test_bad_health_responses_rejected(tmp_path, monkeypatch, status, payload):
    from io import BytesIO
    import os

    # Point both fake services at this process to exercise the real /proc cwd check.
    old = tmp_path / "releases/1.0.0"
    old.mkdir(parents=True)
    (old / "VERSION").write_text(old.name)
    (tmp_path / "current").symlink_to(old)
    monkeypatch.chdir(old)
    monkeypatch.setattr(subprocess, "run", lambda *args, **kw: None)
    monkeypatch.setattr(subprocess, "check_output", lambda *args, **kw: str(os.getpid()))
    response = BytesIO(payload)
    response.status = status
    monkeypatch.setattr(deploy.releases, "urlopen", lambda *a, **kw: response)
    with pytest.raises((ValueError, RuntimeError)):
        deploy.releases.assert_active(tmp_path, old.name)
