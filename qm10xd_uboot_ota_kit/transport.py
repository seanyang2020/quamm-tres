"""Only send credentials to the configured TRES MCP endpoint."""

import base64
import concurrent.futures
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import time
import tomllib
import urllib.request
from urllib.error import HTTPError
from urllib.parse import urlsplit
import zlib

from images import check, BUFFER, LAYOUT


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kw):
        return None


class Tres:
    def __init__(self):
        self.url = os.environ.get("TRES_MCP_URL")
        if self.url:
            self.headers = {"Authorization": "Bearer " + os.environ["TRES_TOKEN"]}
        else:
            home = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
            cfg = tomllib.loads((home / "config.toml").read_text())["mcp_servers"][
                "quamm-tres"
            ]
            self.url = cfg["url"]
            self.headers = cfg["http_headers"]
        self.http = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), NoRedirect()
        )

    def call(self, name, **args):
        msg = dict(
            id=1,
            jsonrpc="2.0",
            method="tools/call",
            params=dict(name=name, arguments=args),
        )
        req = urllib.request.Request(
            self.url,
            json.dumps(msg).encode(),
            {
                **self.headers,
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            },
        )
        with self.http.open(req, timeout=100) as response:
            text = response.read().decode()
        obj = json.loads(
            next(
                (line[5:] for line in text.splitlines() if line.startswith("data:")),
                text,
            )
        )
        check("result" in obj, name + " RPC failed")
        result = obj["result"]
        check(not result.get("isError"), name + " failed")
        v = result.get("structuredContent") or json.loads(result["content"][0]["text"])
        if isinstance(v, dict) and v.get("error"):
            raise RuntimeError(str(v["error"]) + " " + v.get("message", ""))
        return v


def catalog_packages(rpc, version, model="framex"):
    """Read-only catalog access on pre-recovery TRES. No auth header goes to Jenkins."""
    check(re.fullmatch(r"[0-9]{1,12}", version), "Jenkins build number required")
    products = rpc.call("res_list_products", keyword=model)
    if isinstance(products, dict):
        products = products["result"]
    (product,) = [x for x in products if x["type_code"] == model]
    project = product["db_project_name"].replace("\\", "/").rstrip("/")
    host = urlsplit(rpc.url).hostname
    prefix = f"//{host}/versions/"
    if project.startswith(prefix):
        project = f"http://{host}/" + project[len(prefix) :]
    source = urlsplit(project)
    check(
        source.scheme in ("http", "https")
        and source.hostname == host
        and not source.username
        and not source.query
        and not source.fragment,
        "Use TRES recovery tool for remote DB sources",
    )
    features = product.get("feature_filter") or []
    if isinstance(features, str):
        features = (
            json.loads(features)
            if features.startswith("[")
            else re.split("[,;]", features)
        )
    base = f"{project}/{version}/"
    try:
        with rpc.http.open(base + "SHA256SUMS", timeout=15) as response:
            sums = response.read(65536).decode()
    except HTTPError as exc:
        if exc.code != 404 or model == "framex":
            raise
        with rpc.http.open(base, timeout=15) as response:
            html = response.read(1 << 20).decode()
        names = re.findall(
            rf'href="(CURRENT[\w.-]*_J{version}_[\w.-]+\.tar\.gz)"', html
        )
        rows = [
            dict(name=name, url=base + name, sha256=None)
            for name in sorted(set(names))
            if all(word.strip().lower() in name.lower() for word in features)
        ]
        check(rows, "No matching DB packages")
        return rows
    choices = []
    for line in sums.splitlines():
        m = re.fullmatch(r"([a-fA-F0-9]{64})\s+\*?(CURRENT[\w.-]*\.tar\.gz)", line)
        if not m or not all(word.strip().lower() in m[2].lower() for word in features):
            continue
        build = re.search(r"_J(\d+)_", m[2])
        if build and build[1] != version:
            continue
        choices.append(dict(name=m[2], url=base + m[2], sha256=m[1].lower()))
    check(choices, "No matching DB packages with checksums")
    return choices


class Port:
    family = "qm10xd"
    watchdog = False
    preload_addr = 0x41000000
    marker = b"Power on reset"
    stop_bits = "1"

    def __init__(self, tres, lease, slot, node, model="framex"):
        self.call = tres.call
        self.target = dict(lease_id=lease, slot=slot, node_id=node)
        mine = self.call("res_my_leases")
        leases = mine["result"] if isinstance(mine, dict) else mine
        (row,) = [
            item
            for item in leases
            if item["lease_id"] == lease and item["state"] == "GRANTED"
        ]
        self.device = row["device_id"]
        self.adb = row.get("adb_address")
        info = self.call("res_device_info", device_id=self.device)
        self.model = model
        self.validate_device(info)
        (c,) = [
            x
            for x in info["serial_channels"]
            if x["source"]["slot"] == slot
            and x["source"]["node_id"] == node
            and x.get("lease_id") == lease
        ]
        caps = c["capabilities"]
        check(
            c["baud"] == 115200
            and caps.get("provider") == "deskserialhub"
            and caps.get("live_baudrate")
            and "xmodem1k" in caps["modem"]["protocols"],
            "Need a 115200 DeskSerialHub XMODEM-1K channel",
        )
        self.recovery_tool = c.get("recovery", {}).get("tool")
        self.address = (c["source"]["node_ip"], c["tcp_port"])
        self.free()

    def validate_device(self, info):
        check(
            self.model == info["model_class"] == "framex", "Unsupported device profile"
        )

    def op(self, key, **kwargs):
        return self.call("res_serial_" + key, **self.target, **kwargs)

    def free(self):
        status = self.op("status")
        check(
            not status["holders"]
            and not status["modem_busy"]
            and status["effective_baud"] in (None, 115200),
            "Serial port busy or unexpected baud",
        )

    def socket(self):
        t = socket.create_connection(self.address, timeout=5)
        t.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        t.settimeout(0.01)
        return t

    def cycle(self):
        caps = self.call("res_serial_caps", device_id=self.device)
        ports = [p for p in caps["ports"] if p["enabled"] and p["role"] == "power"]
        check(
            len(ports) == 1
            and not ports[0]["shared"]
            and "power_cycle" in caps["power"]["actions"],
            "Dedicated power_cycle required",
        )
        self.free()
        with self.socket() as t, concurrent.futures.ThreadPoolExecutor(1) as pool:
            future = pool.submit(
                self.call,
                "res_serial_action",
                device_id=self.device,
                lease_id=self.target["lease_id"],
                action_key="power_cycle",
                confirm=True,
                hold_ms=2400,
            )
            end = time.monotonic() + 18
            log = b""
            while time.monotonic() < end:
                t.sendall(b" ")
                try:
                    part = t.recv(8192)
                    check(part, "Console closed")
                    log += part
                except socket.timeout:
                    continue
                if b"U-Boot 2017.09" in log and b"uboot#" in log:
                    break
                check(b"Linux version" not in log, "Missed boot window")
            check(
                future.result()["result"] == "ok"
                and self.marker in log
                and b"uboot#" in log,
                "Power cycle / U-Boot failed",
            )
            t.sendall(b"\x03")
        time.sleep(0.4)

    def command(self, cmd, timeout=10):
        # Never send an empty CR: it repeats the last U-Boot command.
        with self.socket() as t:
            raw = cmd.encode("ascii")
            t.sendall(b"\x03" + raw + b"\r")
            end = time.monotonic() + timeout
            buf = b""
            while time.monotonic() < end and len(buf) < 65536:
                try:
                    v = t.recv(8192)
                except socket.timeout:
                    continue
                check(v, "Console closed")
                buf += v
                if raw + b"\r\n" in buf and buf.rstrip().endswith(b"uboot#"):
                    out = buf.split(raw + b"\r\n", 1)[1].decode("ascii", "replace")
                    if self.family == "qm10xv":
                        out = out.replace("\n\r", "\r\n").lstrip("\r")
                    check(
                        not re.search(
                            "ERROR|failed|Unknown command|data abort|timeout", out, re.I
                        ),
                        cmd + ": " + out[:200],
                    )
                    return out
        raise TimeoutError(cmd + ": no U-Boot response " + repr(buf[-100:]))

    def check_board(self, args):
        check("U-Boot 2017.09" in self.command("version"), "U-Boot version")
        bd = self.command("bdinfo")
        for key, value in [
            ("start", 0x40000000),
            ("size", 0x4000000),
            ("baudrate", 115200),
        ]:
            check(int(re.search(key + r"\s*=\s*(\w+)", bd)[1], 0) == value, key)
        for key in ["relocaddr", "sp start", "TLB addr"]:
            check(int(re.search(key + r"\s*=\s*(\w+)", bd)[1], 0) >= 0x41D00000, key)
        check(
            "mtdparts=" + LAYOUT + "\r" in self.command("printenv mtdparts"),
            "Layout mismatch",
        )
        check(
            "bootargs=" + args + "\r" in self.command("printenv bootargs"),
            "Bootargs mismatch",
        )
        check(
            "08f0000c: 00000003" in self.command("md.l 08f0000c 1").lower(), "UART0 LCR"
        )
        check(
            "09200250: 00000000" in self.command("md.l 09200250 1").lower(),
            "UART0 clock",
        )
        self.command("sf probe")
        for cmd in ("loadx", "go", "crc32", "cp", "sf", "icache"):
            self.command("help " + cmd)

    def crc(self, addr, size):
        out = self.command(f"crc32 {addr:x} {size:x}", 30)
        return int(re.search(r"==> ([\da-fA-F]{8})", out)[1], 16)

    def send(self, cmd, data, baud):
        time.sleep(0.35)
        self.free()
        started = time.monotonic()
        switched = False
        job = None
        try:
            check(self.op("write", data=cmd + "\r")["complete"], "Short command")
            time.sleep(0.3)
            if baud != 115200 or self.stop_bits != "1":
                switched = True
                params = {"baud": baud}
                if self.stop_bits != "1":
                    params["stop_bits"] = self.stop_bits
                result = self.op("set_params", params=params)
                if "stop_bits" in params:
                    check(
                        result["params"]["stop_bits"] == self.stop_bits,
                        "Stop bits mismatch",
                    )
                check(result["effective_baud"] == baud, "Baud change failed")
            status = self.op(
                "modem_send",
                protocol="xmodem1k",
                b64=base64.b64encode(data).decode(),
                timeout=1800,
            )
            job = status["job_id"]
            while status["running"]:
                time.sleep(0.6)
                status = self.op("modem_status", job_id=job)
            job = None
            check(
                status["ok"]
                and status["sent"] == len(data)
                and status["sha256"] == hashlib.sha256(data).hexdigest(),
                "Modem send failed",
            )
        finally:
            try:
                if job:
                    self.op("modem_cancel", job_id=job)
                if switched:
                    check(
                        self.op("restore_params")["effective_baud"] == 115200,
                        "Restore failed",
                    )
            finally:
                self.op("close")
        time.sleep(0.6)
        print(
            f"{len(data)} bytes at {baud} baud in {time.monotonic() - started:.1f}s",
            flush=True,
        )

    def stage(self, images, baud):
        preload = (
            Path(__file__).with_name(f"{self.family}_uboot_preload.bin").read_bytes()
        )
        # U-Boot loadx trims trailing XMODEM Ctrl-Z padding, including real bytes.
        if preload.endswith(b"\x1a"):
            preload += b"\0"
        check(0 < len(preload) < 16384, "Invalid preload size")
        self.send(f"loadx {self.preload_addr:x}", preload, 115200)
        check(
            self.crc(self.preload_addr, len(preload)) == zlib.crc32(preload),
            "Preload CRC mismatch",
        )
        if self.family == "qm10xd":
            self.command("icache flush")
        div = {115200: 13, 300000: 5, 500000: 3, 750000: 2, 1500000: 1}[baud]
        for p in images:
            self.transfer(p, div, baud)

    def transfer(self, p, div, baud):
        # MCP servers may cap the HTTP request below 16 MiB. Copy high chunks
        # first so a subsequent receive never overwrites validated bytes.
        chunk = 2 << 20
        print("Staging", p.name, flush=True)
        for off in reversed(range(0, len(p.data), chunk)):
            data = p.data[off : off + chunk]
            n = len(data)
            guard = " 1" if self.watchdog else ""
            self.send(f"go {self.preload_addr:x} {n:x} {div:x}{guard}", data, baud)
            check(self.crc(BUFFER, n) == zlib.crc32(data), p.name + " RAM CRC mismatch")
            if p.addr + off != BUFFER:
                self.command(f"cp.b {BUFFER:x} {p.addr + off:x} {n:x}", 30)
        check(self.crc(p.addr, len(p.data)) == p.crc, p.name + " staged CRC mismatch")
