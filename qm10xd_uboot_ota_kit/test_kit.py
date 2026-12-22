import json
import unittest
from unittest.mock import Mock
import zlib

from images import PARTS, LAYOUT, plan
from ota import commit
from transport import Port


def fixture():
    files = {}
    entries = []
    lines = [
        "SCRIPT!",
        "DONE=yes",
        "REBOOT=no",
        "CMD:",
        f"setenv mtdparts '{LAYOUT}'; mtdparts; sf probe;",
    ]
    for (part, (name, offset, size, _)), data in zip(
        PARTS.items(), [bytes(36) + bytes.fromhex("18286f01"), b"RES!", b"hsqs"]
    ):
        files[name] = data
        entries.append(
            dict(file=name, partition_start=hex(offset), partition_length=hex(size))
        )
        lines.append(
            f"fatload mmc 0:1 40008000 {name};sf erase.part {part};sf write 40008000 {part} {len(data):x};"
        )
    lines.append(f"setenv bootargs 'test {LAYOUT}';")
    files["script.ini"] = "\n".join(lines).encode()
    files["manifest.json"] = json.dumps(
        dict(
            chip_model="QM102D", media_type="nor", package_name="framex", files=entries
        )
    )
    return files


class Safety(unittest.TestCase):
    def test_plan(self):
        files = fixture()
        args, parts = plan(files)
        self.assertEqual([p.name for p in parts], ["kernel-dtb", "logo", "rootfs"])
        self.assertIn(LAYOUT, args)
        for before, after in [
            (b"rootfs 4;", b"rootfs 5;"),
            (b"logo;", b"boot-uboot;"),
            (b"logo.img", b"../logo.img"),
            (b"32k@0", b"64k@0"),
            (b"CMD:", b"CMD:\nsf erase.chip;"),
        ]:
            with self.assertRaises(ValueError):
                plan(
                    {**files, "script.ini": files["script.ini"].replace(before, after)}
                )

    def test_no_erase_before_complete_crc(self):
        args, parts = plan(fixture())
        port = Mock(device="dev", target={"lease_id": "x"})
        port.crc.side_effect = [parts[0].crc, parts[1].crc, -1]
        with self.assertRaises(ValueError):
            commit(port, args, parts, "dev")
        port.command.assert_not_called()
        with self.assertRaises(ValueError):
            commit(port, args, parts, "other")

    def test_reverse_chunks(self):
        import dataclasses

        p = dataclasses.replace(plan(fixture())[1][-1], data=b"a" * (2 << 20) + b"end")
        port = Mock(preload_addr=Port.preload_addr, watchdog=False)
        port.crc.side_effect = [zlib.crc32(b"end"), zlib.crc32(b"a" * (2 << 20)), p.crc]
        Port.transfer(port, p, 1, 1500000)
        self.assertEqual(port.send.call_args_list[0].args[1], b"end")
        port.command.assert_called_once_with("cp.b 40008000 40208000 3", 30)

    def test_daily_catalog(self):
        from io import BytesIO
        from transport import catalog_packages

        rpc = Mock(url="http://build.test/mcp/")
        rpc.call.return_value = {
            "result": [
                dict(
                    type_code="framex",
                    db_project_name=r"\\build.test\versions\framex\framex-DB",
                    feature_filter=["_qm"],
                )
            ]
        }
        name = "CURRENT-build_J1100_260101_qm.tar.gz"
        rpc.http.open.return_value = BytesIO(
            (
                "a" * 64
                + "  "
                + name
                + "\n"
                + "b" * 64
                + "  CURRENT-build_J1100_260101_huwen.tar.gz\n"
            ).encode()
        )
        (chosen,) = catalog_packages(rpc, "1100")
        self.assertEqual(
            chosen["url"], "http://build.test/framex/framex-DB/1100/" + name
        )
        with self.assertRaises(ValueError):
            catalog_packages(rpc, "../")

    def test_reject_incompatible_bootargs(self):
        port = Mock()
        port.command.side_effect = [
            "U-Boot 2017.09",
            "start = 0x40000000 size = 0x4000000 baudrate = 115200 relocaddr = 0x41f40000 sp start = 0x41e00000 TLB addr = 0x41ff0000",
            "mtdparts=" + LAYOUT + "\r",
            "bootargs=mem=35M " + LAYOUT + "\r",
        ]
        with self.assertRaisesRegex(ValueError, "Bootargs mismatch"):
            Port.check_board(port, "mem=32M " + LAYOUT)
        self.assertEqual(port.command.call_count, 4)
