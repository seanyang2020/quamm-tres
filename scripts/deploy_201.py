"""201 host-side deployment. Both units start python -m from current/."""
import base64
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from urllib.request import urlopen

if __package__:
    from . import prune_releases as releases
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import prune_releases as releases


def runtime(root, cwd, *args):
    # pip -m drops sys.path[0]. Keep the same import precedence as both services.
    result = subprocess.run(
        ["runuser", "-u", "quamm", "--", str(root / "venv/bin/python"), "-sB", *args],
        cwd=cwd, env=dict(os.environ, PYTHONPATH=str(cwd)),
        text=True, timeout=240, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)
    if result.returncode:
        print(result.stdout[-2000:], file=sys.stderr)
        result.check_returncode()
    return result.stdout


def dependencies(root, folder, install):
    # Resolve against the actual interpreter. Never uninstall from the shared venv.
    pip = ("-m", "pip", "--disable-pip-version-check", "--no-cache-dir")
    plan = ("install", "--dry-run", "--only-binary=:all:", "--report", "-", "-q",
            "-r", "requirements.txt")
    if install:
        report = json.loads(runtime(root, folder, *pip, *plan))
        pins = [p["metadata"]["name"] + "==" + p["metadata"]["version"]
                for p in report["install"]]
        if pins:
            print("补齐候选版本依赖", *pins, flush=True)
            with tempfile.TemporaryDirectory(dir=root) as tmp:
                shutil.chown(tmp, user="quamm")
                runtime(root, folder, *pip, "install", "--only-binary=:all:",
                        "--no-deps", "--target", tmp, *pins)
                for item in Path(tmp).iterdir():
                    if item.name in ("__pycache__", "bin"):
                        continue
                    target = folder / item.name
                    if target.exists() or target.is_symlink():
                        raise RuntimeError("Dependency collision: " + item.name)
                    if item.is_symlink():
                        raise RuntimeError("Unsafe dependency link")
                    if item.is_dir():
                        shutil.copytree(item, target, symlinks=True)
                    else:
                        shutil.copyfile(item, target, follow_symlinks=False)
    # python -m uses the release directory before site-packages, just like systemd.
    if json.loads(runtime(root, folder, *pip, *plan, "--no-index"))["install"]:
        raise RuntimeError("Incomplete runtime dependencies")
    runtime(root, folder, *pip, "check")
    runtime(root, folder, "-c", "import uvicorn, app.main, app.workers.main")
    print("依赖及 API、Worker 导入检查通过", flush=True)


def smoke(base):
    def fetch(path):
        with urlopen(base.rstrip("/") + path, timeout=8) as response:
            if response.status != 200:
                raise RuntimeError("Unexpected HTTP status for " + path)
            return response.read()
    html = fetch("/")
    asset = re.search(rb'src="\.?(/assets/[\w.-]+\.js)"', html)
    if not asset:
        raise RuntimeError("Missing frontend entry")
    for path in (asset[1].decode(), "/shell.html", "/vendor/xterm.js"):
        if not fetch(path):
            raise RuntimeError("Empty asset " + path)


def healthy(root, version, base="", timeout=60):
    deadline = time.monotonic() + timeout
    previous = None
    while True:
        try:
            pids = releases.assert_active(root, version)
            if previous is not None and previous == pids:
                if base:
                    smoke(base)
                if releases.assert_active(root, version) == pids:
                    print("健康检查通过", version, pids, flush=True)
                    return
            previous = pids
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            previous = None
            if time.monotonic() >= deadline:
                raise RuntimeError("Health check failed for " + version) from exc
        if time.monotonic() >= deadline:
            raise RuntimeError("Unstable services for " + version)
        time.sleep(3)


def switch(root, target, base):
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        link = Path(tmp) / "current"
        link.symlink_to(target)
        os.replace(link, root / "current")
    subprocess.run(["systemctl", "restart", "quamm-tres", "quamm-worker"],
                   check=True, timeout=90)
    healthy(root, target.name, base)


def activate(root, target, base):
    current = root / "current"
    old = current.resolve(strict=True)
    if (not current.is_symlink() or old.parent != root / "releases"
            or not releases.version_key(old.name)
            or (old / "VERSION").read_text().strip() != old.name):
        raise RuntimeError("Invalid rollback release")
    if target == old:
        healthy(root, old.name, base)
        return
    try:
        switch(root, target, base)
    except BaseException:
        if current.resolve() == target:
            try:
                switch(root, old, base)
            except BaseException as exc:
                raise RuntimeError("回滚验收失败，请立即检查两个服务及日志") from exc
            print("已回滚并验证旧版", old.name, file=sys.stderr)
        raise


def deploy(root, stage, version, mode, keep, base):
    if not releases.version_key(version) or mode not in ("sync", "activate", "preflight"):
        raise ValueError("Invalid release arguments")
    dest = root / "releases" / version
    if mode != "preflight" and (dest.exists() or dest.is_symlink()):
        if mode != "activate" or dest.is_symlink() or (dest / "VERSION").read_text().strip() != version:
            raise RuntimeError("拒绝覆盖已有版本")
        print("使用 201 已安装的版本目录", dest, flush=True)
        dependencies(root, dest, False)
    else:
        with tempfile.TemporaryDirectory(dir=root / "releases") as tmp:
            folder = Path(tmp)
            shutil.copytree(stage, folder, dirs_exist_ok=True, symlinks=True)
            if not folder.is_dir() or any(p.is_symlink() for p in folder.rglob("*")):
                raise RuntimeError("Release contains symbolic links")
            if (folder / "VERSION").read_text().strip() != version:
                raise RuntimeError("Incorrect VERSION")
            folder.chmod(0o755)
            dependencies(root, folder, True)
            if mode == "preflight":
                return
            for path in folder.rglob("*"):
                if path.is_symlink():
                    raise RuntimeError("Unsafe dependency link")
                os.chown(path, 0, 0)
                path.chmod(0o555 if path.is_dir() else 0o444)
            folder.chmod(0o555)
            folder.rename(dest)
            print("已安装", dest, flush=True)
    if mode == "activate":
        activate(root, dest, base)
        if not keep:
            releases.prune(root, version)


def interrupted(signum, frame):
    raise SystemExit("Deployment interrupted")


if __name__ == "__main__":
    root = Path("/opt/quamm-tres")
    version, mode, keep, encoded = sys.argv[1:]
    with (root / ".deploy.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for sig in (signal.SIGHUP, signal.SIGTERM):
            signal.signal(sig, interrupted)
        deploy(root, Path(__file__).resolve().parents[1], version, mode,
               keep == "1", base64.b64decode(encoded).decode())
