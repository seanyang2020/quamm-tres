"""QM102V serial recovery. Only the selected profile's system partitions are eligible."""

import json
import re
import struct
import time
import zlib

from images import BUFFER, Image, check
from profiles import XV_CONFIGS
from transport import Port
import ota

M = 1 << 20
BLOCK = 128 << 10
SCRATCH = 0x42C00000
NAND = (
    "mtdparts=spi0.0:128k@0(ddr-parameter),128k@128k(uboot-env),128k@256k(ramboot),"
    "1m@384k(uboot),640k@1408k(padding),2m@2m(logo),1m@4m(misc),6m@5m(recovery),"
    "5m@11m(boot),22m@16m(system),15m@38m(rootfs),35m@53m(data),-@88m(cache)"
)
NOR = (
    "mtdparts=spi0.0:128k@0(ddr-parameter),128k@128k(uboot-env),64k@256k(ramboot),"
    "704k@320k(uboot),3m@1m(kernel),11520k@4m(rootfs),64k@15616k(misc),"
    "448k@15680k(data),-@16128k(oem)"
)
# High addresses first. The last file shares the preload's receive buffer.
PARTS = {
    "study_lv": {
        "boot": ("uImage", 11 * M, 5 * M, BUFFER + 37 * M),
        "rootfs": ("rootfs.ubi", 38 * M, 15 * M, BUFFER + 22 * M),
        "system": ("system.ubi", 16 * M, 22 * M, BUFFER),
    },
    "qm10xv_full": {
        "kernel": ("uImage", M, 3 * M, BUFFER + 12 * M),
        "rootfs": ("rootfs.squashfs", 4 * M, 11520 * 1024, BUFFER),
    },
}


def limits(model):
    return {
        "script.ini": 65536,
        "manifest.json": 65536,
        "default_env.txt": 65536,
        **{v[0]: v[2] for v in PARTS[model].values()},
    }


def kernel(data, nand):
    check(len(data) >= 64, "Short uImage")
    magic, hcrc, _, size, load, entry, dcrc = struct.unpack_from(">7I", data)
    check(
        magic == 0x27051956
        and load == entry == BUFFER
        and size == len(data) - 64
        and size
        and data[28:31] == b"\x05\x02\x02"
        and zlib.crc32(data[:4] + bytes(4) + data[8:64]) == hcrc
        and zlib.crc32(data[64:]) == dcrc,
        "Invalid ARM Linux uImage or CRC",
    )
    if nand:
        data += b"\xff" * (-len(data) % 2048)
    return data


def script_rows(script, nand):
    lines = script.decode("ascii").rstrip("\0\r\n").splitlines()
    check(
        lines[:4]
        == ["SCRIPT!", "DONE=yes", "REBOOT=yes" if nand else "REBOOT=no", "CMD:"],
        "Script header",
    )
    if nand:
        changes = []
        for size, name in re.findall(r"([^:,]+)\(([a-z-]+)\)", NAND):
            if name in {"logo", "misc", "recovery", "boot", "system", "rootfs", "data"}:
                changes.extend(
                    [f"mtdparts del {name};", f"mtdparts add nand0 {size} {name};"]
                )
        check(lines[4:18] == changes, "NAND layout")
        rows = lines[18:]
        allowed = {
            "0": "Flash.img",
            "misc": "misc.img",
            "recovery": "recovery.img",
            "data": "data.ubi",
            "cache": "cache.ubi",
        }
        pattern = r"fatload usb 0:1 41000000 ([\w.]+);nand erase (\w+)(?: 160000)?;nand write 41000000 \2 ([\da-f]{1,8});"
    else:
        check(
            lines[4:6] == ["sf probe;", f"setenv mtdparts '{NOR}';mtdparts;"],
            "NOR layout",
        )
        rows = lines[6:]
        allowed = {"0": "Flash.img", "misc": "misc.img", "data": "data.jffs2"}
        pattern = r"fatload mmc 0:1 41000000 ([\w.]+);sf erase(?:\.part)? (\w+)(?: 100000 )?;sf write 41000000 \2 ([\da-f]{1,8});"
    found = {}
    for row in rows:
        if row.startswith("setenv ") or row in (
            "saveenv;",
            "mtdparts add nand0 -@88m cache;",
            "mtdparts del cache;",
        ):
            continue  # never execute environment commands
        match = re.fullmatch(pattern, row)
        check(match, "Unsupported script row " + row[:80])
        filename, name, length = match.groups()
        check(name not in found, "Duplicate partition")
        if name in allowed:
            check(filename == allowed[name], "Unexpected protected image")
        else:
            cmd = "nand erase" if nand else "sf erase.part"
            check(f";{cmd} {name};" in row, "Invalid erase")
        found[name] = (filename, int(length, 16))
    return {key: v for key, v in found.items() if key not in allowed}


def validate_ubi(data, name):
    check(len(data) >= 3 * BLOCK and len(data) % BLOCK == 0, "UBI size")
    for base in range(0, len(data), BLOCK):
        for offset, magic in ((0, b"UBI#"), (2048, b"UBI!")):
            header = data[base + offset : base + offset + 64]
            check(
                header[:5] == magic + b"\x01"
                and zlib.crc32(header[:60]) ^ 0xFFFFFFFF
                == int.from_bytes(header[60:], "big"),
                "UBI header CRC",
            )
        check(
            struct.unpack_from(">II", data, base + 16) == (2048, 4096), "UBI geometry"
        )
    for base in (0, BLOCK):
        record = data[base + 4096 : base + 4096 + 172]
        check(
            record[16:144].rstrip(b"\0") == name.encode()
            and zlib.crc32(record[:168]) ^ 0xFFFFFFFF
            == int.from_bytes(record[168:], "big"),
            "UBI volume mismatch",
        )


def plan(files, model):
    nand = model == "study_lv"
    layout = NAND if nand else NOR
    manifest = json.loads(files["manifest.json"])
    expected = (
        ("QM102V", "nand", "studypilot") if nand else ("QM102V", "nor", "qm10xv_full")
    )
    check(
        (manifest["chip_model"], manifest["media_type"], manifest["package_name"])
        == expected,
        "Wrong QM102V package",
    )
    env = files["default_env.txt"].decode("ascii").splitlines()
    (args,) = [s[9:] for s in env if s.startswith("bootargs=")]
    check(
        "mtdparts=" + layout in env and args.endswith(" " + layout),
        "Environment layout",
    )
    rows = script_rows(files["script.ini"], nand)
    check(rows.keys() == PARTS[model].keys(), "Unexpected partition set")
    images = []
    for name, (filename, offset, cap, addr) in PARTS[model].items():
        data = files[filename]
        if filename == "uImage":
            data = kernel(data, nand)
        elif nand:
            validate_ubi(data, name)
        else:
            check(data.startswith(b"hsqs"), "SquashFS magic")
        check(
            0 < len(data) <= cap and rows[name] == (filename, len(data)),
            name + " length/name",
        )
        entries = [e for e in manifest["files"] if e["file"] == filename]
        if entries or filename != "uImage":
            check(
                len(entries) == 1
                and int(entries[0]["partition_start"], 0) == offset
                and int(entries[0]["partition_length"], 0) == cap,
                name + " manifest",
            )
        images.append(Image(name, offset, cap, addr, data))
    return args, images


def check_firmware(images, expected=None):
    # SDK embeds the original defconfig filename in /etc/config.gz's FNAME.
    root = next(p.data for p in images if p.name == "rootfs")
    names = re.findall(
        rb"\x1f\x8b\x08\x08.{6}(project_[a-zA-Z0-9_]+_defconfig)\x00", root, re.S
    )
    check(len(names) == 1, "Missing or ambiguous NAND firmware defconfig")
    name = names[0].decode("ascii")
    check(
        name in XV_CONFIGS["study_lv"] and (not expected or name == expected),
        "NAND firmware defconfig mismatch: " + name,
    )
    return name


class XVPort(Port):
    family = "qm10xv"
    preload_addr = 0x42B00000
    marker = b"Fullhan QM102V"
    stop_bits = "2"

    def validate_device(self, info):
        self.defconfig = (info.get("config") or {}).get("defconfig")
        check(
            info["model_class"] == self.model
            and self.defconfig in XV_CONFIGS[self.model],
            "Device model or defconfig mismatch",
        )

    def check_watchdog(self):
        out = self.command("md.l 09600004 1").lower()
        check(
            re.search(r"09600004: 0000000[048c]\b", out),
            "WDT active, IRQ enabled or unreadable",
        )

    def test_watchdog_reset(self):
        """Deliberately withhold the first XMODEM packet. Never erase or reset via CLI."""
        check(
            self.watchdog and self.model == "study_lv",
            "Watchdog test requires a study_lv lease",
        )
        self.stage([], 115200)
        self.free()
        with self.socket() as t:
            command = f"go {self.preload_addr:x} 10000 d 1"
            start = time.monotonic()
            t.sendall(b"\x03" + command.encode() + b"\r")
            log = b""
            while time.monotonic() - start < 25 and len(log) < 65536:
                try:
                    data = t.recv(8192)
                except TimeoutError:
                    continue
                check(data, "Console closed during watchdog test")
                log += data
                after = log.partition(b"Starting application at ")[2]
                if b"U-Boot 2017.09" in after and self.marker in after:
                    elapsed = time.monotonic() - start
                    check(
                        elapsed >= 9
                        and b"C" in after.partition(b"U-Boot")[0]
                        and b"uboot#" not in after,
                        "Unexpected boot sequence, check reset cause",
                    )
                    print(
                        f"U-Boot returned after {elapsed:.1f}s. Verify Linux boot and ADB."
                    )
                    return
                check(b"uboot#" not in after, "Preload returned without watchdog reset")
        raise TimeoutError(
            "Watchdog reset not confirmed, verify board power and console"
        )

    def check_board(self, args):
        nand = self.model == "study_lv"
        check("U-Boot 2017.09" in self.command("version"), "U-Boot version")
        bd = self.command("bdinfo")

        def value(name):
            match = re.search(name + r"\s*=\s*(\w+)", bd)
            check(match, "Missing bdinfo " + name)
            return int(match[1], 0)

        check(
            value("start") == 0x40000000
            and value("size") == 64 * M
            and value("baudrate") == 115200,
            "RAM or baud mismatch",
        )
        for key in ("sp start", "relocaddr", "TLB addr"):
            if key == "TLB addr" and (key not in bd or not value(key)):
                continue
            check(value(key) >= SCRATCH + 2 * M, "Unsafe RAM layout")
        layout = NAND if nand else NOR
        for var, expected in [
            ("mtdparts", layout),
            ("bootargs", args),
            ("mtdids", ("nand0" if nand else "nor0") + "=spi0.0"),
        ]:
            check(
                f"{var}={expected}" in self.command("printenv " + var).splitlines(),
                var + " mismatch",
            )
        boot = self.command("printenv bootcmd")
        pattern = (
            r"nand read 0x40007fc0 boot (?:0x)?([\da-fA-F]+);"
            if nand
            else r"sf probe 0;\s*sf read 0x40007fc0 kernel (?:0x)?([\da-fA-F]+);"
        )
        size = re.search(r"(?m)^bootcmd=" + pattern + r"\s*bootm 0x40007fc0\r?$", boot)
        check(
            size and self.kernel_size <= int(size[1], 16) <= 8 * M,
            "Unsafe bootcmd or short kernel read",
        )
        check(
            "08f0000c: 00000007" in self.command("md.l 08f0000c 1").lower(),
            "Expected UART0 8N2",
        )
        for cmd in ("loadx", "go", "crc32", "cp", "mw"):
            self.command("help " + cmd)
        if self.watchdog:
            check(nand, "Unsupported watchdog profile")
            self.check_watchdog()
        if nand:
            check(
                "sector size 128 KiB" in self.command("nand info"),
                "Unexpected erase block",
            )
            bad = self.command("nand bad", 45).strip()
            check(
                re.fullmatch(
                    r"Device 0 bad blocks:\s*(?:[\da-fA-F]{8}\s+)*uboot#", bad
                ),
                "Unexpected bad block report",
            )
            for address in re.findall(r"\b[\da-fA-F]{8}\b", bad):
                check(
                    not 11 * M <= int(address, 16) < 53 * M, "Bad block in update range"
                )
        else:
            self.command("help sf")
            self.command("sf probe")


def verify_flash(port, part, nand):
    for start in range(0, len(part.data), M):
        block = part.data[start : start + M]
        n = len(block)
        port.command(f"mw.b {SCRATCH:x} a5 {n:x}", 45)
        cmd = "nand" if nand else "sf"
        response = port.command(
            f"{cmd} read {SCRATCH:x} {part.offset + start:x} {n:x}", 60
        )
        if nand:
            check(
                f"{n} bytes read: OK" in response
                and "skipping" not in response.lower(),
                "NAND read failed",
            )
        check(
            port.crc(SCRATCH, n) == zlib.crc32(block), part.name + " flash CRC mismatch"
        )


def commit(port, args, images, device):
    check(device == port.device, "Wrong device ID")
    port.call("res_heartbeat", lease_id=port.target["lease_id"])
    port.free()
    port.check_board(args)
    ota.verify_staging(port, images)
    nand = port.model == "study_lv"
    for part in reversed(images):
        n = len(part.data)
        port.free()
        check(port.crc(part.addr, n) == part.crc, "Source CRC changed")
        if nand:
            out = port.command(f"nand erase {part.offset:x} {part.capacity:x}", 180)
            check(
                "NAND erase:" in out
                and re.search(r"OK\s+uboot#\s*$", out)
                and "skipping" not in out.lower(),
                "NAND erase failed",
            )
            out = port.command(f"nand write {part.addr:x} {part.offset:x} {n:x}", 240)
            check(
                f"{n} bytes written: OK" in out and "skipping" not in out.lower(),
                "NAND write failed",
            )
        else:
            out = port.command(f"sf erase.part {part.name}", 180)
            check(
                f"Partition '{part.name}' ({part.capacity} bytes @ 0x{part.offset:x}) Erased: OK"
                in out,
                "NOR erase failed",
            )
            port.command(f"sf write {part.addr:x} {part.name} {n:x}", 240)
        verify_flash(port, part, nand)
        print(f"{part.name} flash CRC32 {part.crc:08x} OK", flush=True)


if __name__ == "__main__":
    import sys

    ota.main(sys.modules[__name__])
