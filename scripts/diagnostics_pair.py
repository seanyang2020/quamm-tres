"""Prepare a private pilot pairing directory offline. No network access."""

import argparse
import hashlib
import json
import os
from pathlib import Path
from urllib.parse import urlsplit
import re
import secrets


def valid_origin(origin: str) -> bool:
    try:
        parsed = urlsplit(origin)
        return bool(
            parsed.scheme == "https"
            and parsed.hostname
            and parsed.port != 0
            and origin == "https://" + parsed.netloc
            and re.fullmatch(r"[A-Za-z0-9.-]+(?::[0-9]{1,5})?", parsed.netloc)
        )
    except ValueError:
        return False


def provision(directory: Path, site: str, origins: list[str], pairs: list[str]):
    if not re.fullmatch(r"[a-zA-Z0-9_.-]{1,64}", site):
        raise ValueError("站点编号无效")
    if not origins or not all(valid_origin(value) for value in origins):
        raise ValueError("请指定可信 HTTPS Origin，不含路径")
    if os.name != "posix":
        raise ValueError("请在受保护的 Linux 管理机上生成配对材料")
    nodes = {}
    private = {}
    for arg in pairs:
        node, _, edition = arg.partition("=")
        if (
            not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", node)
            or node in nodes
            or edition not in ("main", "feat")
        ):
            raise ValueError("请为每个节点指定唯一的 node_id=main 或 node_id=feat")
        key = secrets.token_urlsafe(32)
        nodes[node] = {
            "edition": edition,
            "sha256": hashlib.sha256(key.encode()).hexdigest(),
        }
        private[node] = key
    if not nodes:
        raise ValueError("需要至少一个节点")
    directory.mkdir(mode=0o700)

    def write(name, data):
        with os.fdopen(
            os.open(directory / name, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w"
        ) as stream:
            stream.write(data)

    write(
        "registry.json",
        json.dumps(
            dict(site=site, enabled=False, origins=origins, nodes=nodes), indent=2
        ),
    )
    for node, key in private.items():
        write(node + ".key", key + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--site", required=True)
    parser.add_argument("--origin", action="append", required=True)
    parser.add_argument("--node", action="append", required=True)
    args = parser.parse_args()
    provision(args.directory, args.site, args.origin, args.node)
    print(
        "已生成默认关闭的 registry.json 和各节点独立密钥。仅将 registry.json 部署到中心。"
    )
