"""FrameX serial recovery. No writes unless --flash-device matches the active lease."""

import argparse
import time

from images import check, daily, local, READBACK
from transport import Port, Tres, catalog_packages


def flash_crc(port, part, size):
    # Poison scratch before reading so an ignored read cannot pass using cached data.
    port.command(f"mw.b {READBACK:x} a5 {size:x}", 45)
    port.command(f"sf read {READBACK:x} {part.offset:x} {size:x}", 60)
    return port.crc(READBACK, size)


def verify_staging(port, images):
    for part in images:
        check(
            port.crc(part.addr, len(part.data)) == part.crc,
            part.name + " staged CRC changed",
        )


def commit(port, bootargs, images, device):
    check(device == port.device, "Confirm the exact leased device ID")
    port.call("res_heartbeat", lease_id=port.target["lease_id"])
    port.free()
    port.check_board(bootargs)
    verify_staging(port, images)
    # Keep the running boot chain, environment, device identity and user data.
    for part in reversed(images):
        n = len(part.data)
        port.free()
        check(port.crc(part.addr, n) == part.crc, "Source CRC changed")
        if flash_crc(port, part, n) != part.crc:
            print("Writing", part.name, flush=True)
            response = port.command(f"sf erase.part {part.name}", 180)
            expected = f"Partition '{part.name}' ({part.capacity} bytes @ 0x{part.offset:x}) Erased: OK"
            check(expected in response, "Unexpected erase result: " + response[:200])
            port.command(f"sf write {part.addr:x} {part.name} {n:x}", 240)
            check(
                flash_crc(port, part, n) == part.crc, part.name + " readback mismatch"
            )
        print(f"{part.name} flash CRC32 {part.crc:08x} OK", flush=True)


def reset(port):
    port.free()
    with port.socket() as t:
        t.sendall(b"\x03reset\r")
        log = b""
        end = time.monotonic() + 90
        while time.monotonic() < end:
            try:
                msg = t.recv(8192)
            except TimeoutError:
                continue
            if not msg:
                break
            log += msg
            if b"Linux version" in log or b"bootanimation" in log:
                print("Linux boot detected, verify ADB and application health")
                return
    raise RuntimeError("No Linux boot confirmation, check console before retrying")


def restore_adb(port, timeout=100):
    """Only after a confirmed Linux boot, use the debug firmware's existing adbd."""
    end = time.monotonic() + timeout

    def shell(t, cmd, marker):
        t.sendall(cmd + b"\r")
        buf = b""
        until = min(end, time.monotonic() + 3)
        while time.monotonic() < until:
            try:
                part = t.recv(8192)
            except TimeoutError:
                continue
            if not part:
                return False
            buf = (buf + part)[-8192:]
            if marker in buf:
                return True
        return False

    # The bridge can disconnect during Linux startup. Each attempt must
    # identify a live shell via a marker that cannot occur in the echo.
    while time.monotonic() < end:
        time.sleep(2)
        status = port.op("status")
        if status["holders"] or status["modem_busy"]:
            continue
        try:
            with port.socket() as t:
                if not shell(
                    t,
                    b'test -r /proc/uptime && pidof qxosui && echo QMOS"_LINUX"',
                    b"QMOS_LINUX",
                ):
                    continue
                if shell(
                    t,
                    b"pidof adbd >/dev/null || setsid /sbin/adbd -o /dev/null </dev/null >/dev/null 2>&1; "
                    b'sleep 1; pidof adbd >/dev/null && echo QMOS"_ADB"',
                    b"QMOS_ADB",
                ):
                    break
        except (ConnectionError, TimeoutError):
            continue
    else:
        raise TimeoutError("Could not verify FrameX Linux and adbd")
    while time.monotonic() < end:
        result = port.call("res_device_reprobe", device_id=port.device)
        if result.get("level") == "L3" and not result.get("last_probe_error"):
            print("TRES L3", result.get("firmware"))
            return
        time.sleep(4)
    raise TimeoutError("Linux is up but TRES could not verify ADB")


def main(xv=None):
    parser = argparse.ArgumentParser(description=xv.__doc__ if xv else __doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--images", help="SDK qmimages directory")
    source.add_argument("--db", help="Jenkins build number from res_firmware_versions")
    parser.add_argument("--package", help="Exact DB package basename")
    parser.add_argument("--lease")
    parser.add_argument("--slot", type=int)
    parser.add_argument("--node")
    parser.add_argument(
        "--baud",
        type=int,
        choices=[115200, 300000, 500000, 750000, 1500000],
        default=1500000,
    )
    parser.add_argument(
        "--cycle",
        action="store_true",
        help="Power cycle the board to interrupt autoboot",
    )
    parser.add_argument(
        "--restore-adb",
        action="store_true",
        help="Start missing adbd after Linux boot and reprobe",
    )
    parser.add_argument(
        "--stage", action="store_true", help="Transfer images to RAM only"
    )
    parser.add_argument(
        "--flash-device", metavar="DEVICE_ID", help="Confirm write and reboot"
    )
    if xv:
        parser.add_argument(
            "--watchdog",
            action="store_true",
            help="study_lv only, reset on stalled RAM receive",
        )
        parser.add_argument(
            "--test-watchdog",
            action="store_true",
            help="With --stage --watchdog, withhold data and observe reset",
        )
        parser.add_argument("--model", required=True, choices=xv.XV_CONFIGS)
        parser.add_argument(
            "--sha256", help="Trusted package digest if DB lacks SHA256SUMS"
        )
    args = parser.parse_args()
    model = args.model if xv else "framex"
    profile = (
        dict(limits=xv.limits(model), parse=lambda files: xv.plan(files, model))
        if xv
        else {}
    )
    if (
        xv
        and args.watchdog
        and (model != "study_lv" or not (args.stage or args.flash_device))
    ):
        parser.error("--watchdog requires study_lv and --stage or --flash-device")
    if xv and args.test_watchdog and not (args.watchdog and args.stage):
        parser.error("--test-watchdog requires --stage --watchdog")
    if xv and args.restore_adb:
        parser.error("--restore-adb is FrameX only")
    if args.restore_adb and not args.flash_device:
        parser.error("--restore-adb requires --flash-device")
    if args.cycle and not (args.stage or args.flash_device):
        parser.error("--cycle requires --stage or --flash-device")
    if args.flash_device and args.stage:
        parser.error("Choose RAM-only or flash")
    port = None
    if args.db or args.stage or args.flash_device:
        rpc = Tres()
    if args.stage or args.flash_device or (args.db and args.lease):
        check(
            args.lease and args.node and args.slot is not None,
            "Specify --lease --node --slot",
        )
        port = (xv.XVPort if xv else Port)(rpc, args.lease, args.slot, args.node, model)
        if args.flash_device:
            check(args.flash_device == port.device, "Wrong device ID")
    if args.db:
        tool = "res_qm10xv_recovery" if xv else "res_qm10xd_recovery"
        if port and port.recovery_tool == tool:
            choices = rpc.call(tool, **port.target, version=args.db)["packages"]
        else:
            choices = catalog_packages(rpc, args.db, model)
        for item in choices:
            print(item["name"], item["sha256"] or "trusted --sha256 required")
        if not args.package:
            check(not (args.stage or args.flash_device), "Specify --package")
            return
        (item,) = [p for p in choices if p["name"] == args.package]
        digest = item["sha256"]
        if xv and args.sha256:
            check(not digest or args.sha256 == digest, "Digest conflicts with DB")
            digest = args.sha256
        check(digest, "Supply trusted --sha256")
        bootargs, images = daily(
            item["url"], digest, family="qm10xv" if xv else "qm10xd", **profile
        )
    else:
        bootargs, images = local(args.images, **profile)
    if model == "study_lv":
        print(xv.check_firmware(images, port.defconfig if port else None))
    print(bootargs)
    for p in images:
        print(
            f"{p.name} offset={p.offset:#x} length={len(p.data):#x} crc32={p.crc:08x}"
        )
    if not (args.stage or args.flash_device):
        return
    if xv:
        port.watchdog = args.watchdog
        port.kernel_size = len(images[0].data)
    if args.cycle:
        port.cycle()
    port.check_board(bootargs)
    if xv and args.test_watchdog:
        port.test_watchdog_reset()
        return
    port.stage(images, args.baud)
    verify_staging(port, images)
    if xv and port.watchdog:
        port.check_watchdog()
    if args.flash_device:
        (xv.commit if xv else commit)(port, bootargs, images, args.flash_device)
        reset(port)
        if args.restore_adb:
            restore_adb(port)
    else:
        print("RAM verified. No flash writes. Board remains in U-Boot.")


if __name__ == "__main__":
    main()
