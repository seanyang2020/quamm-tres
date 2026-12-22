"""FrameX NOR profile. Parse data only, never source downloaded commands."""

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
import tarfile
import tempfile
from urllib.request import urlopen
import zlib

LAYOUT = (
    "mtdparts=spi-nor:32k@0(boot-spl),32k@32k(ukey),928k@64k(boot-uboot),"
    "32k@992k(misc),3m@1m(kernel-dtb),11m@4m(rootfs),512k@15m(logo),"
    "448k@15872k(data),-@16320k(factory)"
)
# U-Boot's DMA/readback buffer is separate. Stage the largest file last.
BUFFER = 0x40008000
READBACK = 0x41100000
PARTS = {
    "kernel-dtb": ("zImage-dtb", 0x100000, 0x300000, 0x40B10000),
    "logo": ("logo.img", 0xF00000, 0x80000, 0x40E10000),
    "rootfs": ("rootfs.squashfs", 0x400000, 0xB00000, BUFFER),
}
KEEP = {
    "boot-spl": "u-boot-spl-header.img",
    "boot-uboot": "u-boot.bin",
    "misc": "misc.img",
    "data": "data.jffs2",
}
LIMITS = {
    "script.ini": 65536,
    "manifest.json": 65536,
    **{f: size for f, _, size, _ in PARTS.values()},
}
ROW = re.compile(
    r"fatload mmc 0:1 40008000 ([\w.-]+);\s*sf erase\.part ([\w-]+);"
    r"\s*sf write 40008000 \2 ([0-9a-fA-F]{1,8});"
)


def check(ok, message):
    if not ok:
        raise ValueError(message)


@dataclass(frozen=True)
class Image:
    name: str
    offset: int
    capacity: int
    addr: int
    data: bytes

    @property
    def crc(self):
        return zlib.crc32(self.data)


def plan(files):
    manifest = json.loads(files["manifest.json"])
    check(
        (manifest["chip_model"], manifest["media_type"], manifest["package_name"])
        == ("QM102D", "nor", "framex"),
        "Not a FrameX QM102D NOR package",
    )
    lines = files["script.ini"].decode("ascii").splitlines()
    check(
        lines[:4] == ["SCRIPT!", "DONE=yes", "REBOOT=no", "CMD:"],
        "Unexpected script header",
    )
    check(
        lines[4] == f"setenv mtdparts '{LAYOUT}'; mtdparts; sf probe;",
        "Unexpected layout",
    )
    rows = {}
    for line in lines[5:]:
        if line.startswith(("setenv ", "env ")):
            continue  # never execute or import environment from firmware
        m = ROW.fullmatch(line)
        check(m, f"Unsupported script row {line[:80]}")
        filename, key, size = m.groups()
        check(
            key not in rows and (key in PARTS or KEEP.get(key) == filename),
            "Invalid partition",
        )
        rows[key] = (filename, int(size, 16))
    images = []
    for key, (filename, offset, capacity, addr) in PARTS.items():
        data = files[filename]
        check(
            rows.get(key) == (filename, len(data)) and 0 < len(data) <= capacity,
            key + " size/name",
        )
        entries = [x for x in manifest["files"] if x.get("file") == filename]
        check(
            len(entries) == 1
            and int(entries[0]["partition_start"], 0) == offset
            and int(entries[0]["partition_length"], 0) == capacity,
            key + " manifest mismatch",
        )
        images.append(Image(key, offset, capacity, addr, data))
    check(
        images[0].data[36:40] == bytes.fromhex("18286f01")
        and images[1].data.startswith(b"RES!")
        and images[2].data.startswith(b"hsqs"),
        "Image magic mismatch",
    )
    bootargs = [s.split("'")[1] for s in lines if s.startswith("setenv bootargs '")]
    check(len(bootargs) == 1 and bootargs[0].endswith(LAYOUT), "Invalid bootargs")
    return bootargs[0], images


def local(path, limits=LIMITS, parse=plan):
    files = {}
    for name, limit in limits.items():
        p = Path(path) / name
        check(p.is_file() and p.stat().st_size <= limit, name)
        files[name] = p.read_bytes()
    return parse(files)


def daily(url, sha256, limits=LIMITS, parse=plan, family="qm10xd"):
    check(re.fullmatch("[0-9a-f]{64}", sha256), "SHA256 required")
    with tempfile.TemporaryFile() as tmp:
        digest = hashlib.sha256()
        with urlopen(url, timeout=60) as response:
            while block := response.read(1 << 20):
                check(tmp.tell() + len(block) <= 512 << 20, "Package too large")
                tmp.write(block)
                digest.update(block)
        check(digest.hexdigest() == sha256, "DB checksum mismatch")
        tmp.seek(0)
        files = {}
        with tarfile.open(fileobj=tmp, mode="r|gz") as tar:
            for item in tar:
                check(item.offset_data + item.size <= 2 << 30, "Archive too large")
                name = item.name.removeprefix("./").removeprefix(
                    f"out/{family}_linux/qmimages/"
                )
                if name not in limits or not item.name.endswith("/qmimages/" + name):
                    continue
                check(
                    item.isfile()
                    and name not in files
                    and 0 < item.size <= limits[name],
                    name,
                )
                files[name] = tar.extractfile(item).read()
        return parse(files)
