"""Remove superseded TRES code after activation. Keep runtime files outside releases."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from urllib.request import urlopen


def version_key(name):
    if re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", name):
        return tuple(map(int, name.split(".")))


def assert_active(root, version):
    pids = []
    active = root / "releases" / version
    if not version_key(version) or active.is_symlink() or (root / "current").resolve() != active:
        raise RuntimeError("Unexpected current release")
    if (active / "VERSION").read_text().strip() != version:
        raise RuntimeError("Unexpected release marker")
    for service in ("quamm-tres", "quamm-worker"):
        subprocess.run(["systemctl", "is-active", "--quiet", service], check=True, timeout=5)
        pid = subprocess.check_output(["systemctl", "show", "-p", "MainPID", "--value", service],
                                      text=True, timeout=5).strip()
        if Path("/proc", pid, "cwd").resolve() != active:
            raise RuntimeError("Service has not switched: " + service)
        pids.append(pid)
    with urlopen("http://127.0.0.1:9100/api/health", timeout=8) as response:
        if response.status != 200:
            raise RuntimeError("Unexpected health HTTP status")
        health = json.load(response)
    if health.get("status") != "ok" or health.get("version") != version:
        raise RuntimeError("Unexpected health response")
    return tuple(pids)


def preserve_data(folder, dest):
    for base, dirs, files in os.walk(folder, topdown=True, onerror=raise_error):
        for name in dirs[:] + files:
            src = Path(base) / name
            if name in dirs and not src.is_symlink() and src.is_mount():
                raise RuntimeError("Mounted directory: " + str(src))
            if name == "pytest.ini":
                continue
            if name.lower() in {"var", "data", "backup", "backups", "config", "logs", "etc"} or re.search(
                    r"(^\.env(?!\.example)|\.(db|sqlite3?|log)([.\-]|$)|\.(ini|conf|pem|key)$)", name, re.I):
                out = dest / src.relative_to(folder)
                if not dest.exists():
                    dest.mkdir(mode=0o700, parents=True)
                out.parent.mkdir(parents=True, exist_ok=True)
                if out.exists() or out.is_symlink():
                    raise FileExistsError(out)
                if name in dirs:
                    dirs.remove(name)
                src.rename(out)


def raise_error(exc):
    raise exc


def prune(root, version):
    assert_active(root, version)
    used = set()
    for cwd in Path("/proc").glob("[0-9]*/cwd"):
        try:
            used.update(cwd.resolve(strict=True).parents)
            used.add(cwd.resolve(strict=True))
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue
    for old in sorted((root / "releases").iterdir()):
        key = version_key(old.name)
        if old in used or not key or key >= version_key(version) or old.is_symlink() or not old.is_dir() or old.is_mount():
            continue
        marker = old / "VERSION"
        if marker.is_symlink() or not marker.is_file() or marker.read_text().strip() != old.name:
            continue
        if (root / "current").resolve() != root / "releases" / version:
            raise RuntimeError("Release changed during cleanup")
        preserve_data(old, root / "retained-data" / old.name)
        shutil.rmtree(old)
        print("Removed", old.name)


if __name__ == "__main__":
    prune(Path("/opt/quamm-tres"), sys.argv[1])
