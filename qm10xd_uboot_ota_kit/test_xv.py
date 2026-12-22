import json
import struct
import unittest
from unittest.mock import Mock
import zlib
import xv


def make_kernel():
    data = bytearray(68)
    struct.pack_into(
        ">7I", data, 0, 0x27051956, 0, 0, 4, xv.BUFFER, xv.BUFFER, zlib.crc32(data[64:])
    )
    data[28:31] = b"\x05\x02\x02"
    struct.pack_into(">I", data, 4, zlib.crc32(data[:64]))
    return bytes(data)


def ubi(name):
    b = bytearray(xv.BLOCK)
    b[:5] = b"UBI#\x01"
    b[2048:2053] = b"UBI!\x01"
    struct.pack_into(">II", b, 16, 2048, 4096)
    b[4112 : 4112 + len(name)] = name.encode()
    for start, n in ((0, 60), (2048, 60), (4096, 168)):
        struct.pack_into(
            ">I", b, start + n, zlib.crc32(b[start : start + n]) ^ 0xFFFFFFFF
        )
    return bytes(b) * 3


def fixture():
    files = {
        "uImage": make_kernel(),
        "rootfs.ubi": ubi("rootfs"),
        "system.ubi": ubi("system"),
    }
    files["default_env.txt"] = f"bootargs=test {xv.NAND}\nmtdparts={xv.NAND}".encode()
    lines = ["SCRIPT!", "DONE=yes", "REBOOT=yes", "CMD:"]
    for name, size in zip(
        "logo misc recovery boot system rootfs data".split(),
        "2m@2m 1m@4m 6m@5m 5m@11m 22m@16m 15m@38m 35m@53m".split(),
    ):
        lines.extend([f"mtdparts del {name};", f"mtdparts add nand0 {size} {name};"])
    entries = []
    for name, (file, offset, cap, _) in xv.PARTS["study_lv"].items():
        length = 2048 if name == "boot" else len(files[file])
        lines.append(
            f"fatload usb 0:1 41000000 {file};nand erase {name};nand write 41000000 {name} {length:x};"
        )
        if name != "boot":
            entries.append(
                dict(file=file, partition_start=hex(offset), partition_length=hex(cap))
            )
    files["script.ini"] = "\n".join(lines).encode() + b"\x00\n"
    files["manifest.json"] = json.dumps(
        dict(
            chip_model="QM102V",
            media_type="nand",
            package_name="studypilot",
            files=entries,
        )
    ).encode()
    return files


class Study(unittest.TestCase):
    def test_padding_and_profile(self):
        files = fixture()
        _, parts = xv.plan(files, "study_lv")
        self.assertEqual(parts[0].data, make_kernel().ljust(2048, b"\xff"))
        with self.assertRaises(ValueError):
            xv.plan(files, "qm10xv_full")
        for table in xv.PARTS.values():
            top = xv.XVPort.preload_addr
            for _, _, cap, addr in table.values():
                self.assertLessEqual(addr + cap, top)
                top = addr
            self.assertEqual(top, xv.BUFFER)

    def test_reject_corruption(self):
        files = fixture()
        for name, bad in [
            ("uImage", make_kernel()[:-1] + b"x"),
            ("script.ini", files["script.ini"].replace(b"boot 800;", b"boot 801;")),
            ("script.ini", files["script.ini"].replace(b"5m@11m", b"6m@11m")),
            (
                "script.ini",
                files["script.ini"].replace(b"nand erase boot", b"nand erase data"),
            ),
            ("system.ubi", files["rootfs.ubi"]),
            ("rootfs.ubi", b"Z" + files["rootfs.ubi"][1:]),
        ]:
            with self.assertRaises(ValueError):
                xv.plan({**files, name: bad}, "study_lv")

    def test_board(self):
        port = xv.XVPort.__new__(xv.XVPort)
        port.model = "study_lv"
        port.kernel_size = 2048
        replies = {
            "version": "U-Boot 2017.09",
            "bdinfo": "start = 0x40000000 size = 0x4000000 baudrate = 115200 relocaddr = 0x43f40000 sp start = 0x43000000",
            "printenv mtdparts": "mtdparts=" + xv.NAND,
            "printenv bootargs": "bootargs=test " + xv.NAND,
            "printenv mtdids": "mtdids=nand0=spi0.0",
            "printenv bootcmd": "bootcmd=nand read 0x40007fc0 boot 0x800000;bootm 0x40007fc0\r\nuboot#",
            "md.l 08f0000c 1": "08f0000c: 00000007",
            "nand info": "Device 0: NAND, sector size 128 KiB",
            "nand bad": "Device 0 bad blocks:\r\n  07000000\r\nuboot#",
        }
        port.command = lambda cmd, *args: replies.get(cmd, "")
        port.check_board("test " + xv.NAND)
        replies["nand bad"] = replies["nand bad"].replace("07000000", "01000000")
        with self.assertRaisesRegex(ValueError, "Bad block"):
            port.check_board("test " + xv.NAND)

    def test_write_and_readback(self):
        args, parts = xv.plan(fixture(), "study_lv")
        port = Mock(model="study_lv", device="target", target={"lease_id": "L"})
        port.crc.side_effect = [p.crc for p in parts] + [
            p.crc for p in reversed(parts) for _ in range(2)
        ]

        def command(cmd, *rest):
            if cmd.startswith("nand erase"):
                return "NAND erase: OK\r\nuboot#"
            if cmd.startswith("nand"):
                op = "read" if "read" in cmd else "written"
                return f"{int(cmd.split()[-1], 16)} bytes {op}: OK"

        port.command.side_effect = command
        xv.commit(port, args, parts, "target")
        self.assertEqual(
            [
                c.args[0]
                for c in port.command.call_args_list
                if c.args[0].startswith("nand erase")
            ],
            [
                "nand erase 1000000 1600000",
                "nand erase 2600000 f00000",
                "nand erase b00000 500000",
            ],
        )
        port.command.reset_mock()
        port.crc.side_effect = [parts[0].crc, parts[1].crc, -1]
        with self.assertRaises(ValueError):
            xv.commit(port, args, parts, "target")
        port.command.assert_not_called()

    def test_watchdog_opt_in(self):
        port = xv.XVPort.__new__(xv.XVPort)
        port.command = Mock(return_value="09600004: 0000000e")
        with self.assertRaises(ValueError):
            port.check_watchdog()
        port.command.return_value = "09600004: 00000000"
        port.check_watchdog()
        part = xv.plan(fixture(), "study_lv")[1][2]
        port.crc = Mock(return_value=part.crc)
        port.send = Mock()
        for enabled, flag in ((False, ""), (True, " 1")):
            port.watchdog = enabled
            port.transfer(part, 1, 1500000)
            self.assertEqual(port.send.call_args.args[0], "go 42b00000 60000 1" + flag)

    def test_baowei_fingerprint_required(self):
        from profiles import BAOWEI
        from dataclasses import replace

        root = xv.plan(fixture(), "study_lv")[1][1]

        def embedded(name):
            return b"\x1f\x8b\x08\x08" + bytes(6) + name.encode() + b"\0"

        names = [embedded(name) for name in xv.XV_CONFIGS["study_lv"]]
        self.assertEqual(
            xv.check_firmware([replace(root, data=names[1])], BAOWEI), BAOWEI
        )
        for data in (b"", names[0], b"".join(names)):
            with self.assertRaises(ValueError):
                xv.check_firmware([replace(root, data=data)], BAOWEI)

    def test_preload_ctrl_z_is_preserved(self):
        from unittest.mock import patch

        port = xv.XVPort.__new__(xv.XVPort)
        port.send = Mock()
        port.crc = Mock(return_value=zlib.crc32(b"abc\x1a\0"))
        with patch("pathlib.Path.read_bytes", return_value=b"abc\x1a"):
            port.stage([], 115200)
        port.send.assert_called_once_with("loadx 42b00000", b"abc\x1a\0", 115200)

    def test_live_lf_cr_console(self):
        port = xv.XVPort.__new__(xv.XVPort)
        from unittest.mock import MagicMock

        port.socket = MagicMock()
        port.socket.return_value.__enter__.return_value.recv.return_value = b"<INTERRUPT>\n\ruboot#printenv bootcmd\r\n\rbootcmd=nand read 0x40007fc0 boot 0x800000;bootm 0x40007fc0\n\ruboot#"
        out = port.command("printenv bootcmd")
        self.assertTrue(out.startswith("bootcmd="))
        self.assertTrue(out.endswith("\r\nuboot#"))
