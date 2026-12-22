"""Deterministic, allowlisted release assets. No credentials or local build trees."""

from functools import lru_cache
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile, ZipInfo

VERSION = "1.0.0"
FAMILIES = ("qm10xd", "qm10xv")
SOURCE = Path(__file__).resolve().parents[2] / "qm10xd_uboot_ota_kit"


@lru_cache(maxsize=2)
def archive(family):
    if family not in FAMILIES:
        raise ValueError("Unknown family")
    files = ["images.py", "ota.py", "transport.py", f"{family}_uboot_preload.bin"]
    if family == "qm10xv":
        files.extend(["profiles.py", "xv.py", "README-XV.md"])
    else:
        files.append("README.md")
    data = BytesIO()
    with ZipFile(data, "w") as out:
        for name in files:
            info = ZipInfo(
                f"{family}_uboot_ota_kit/" + name.replace("README-XV", "README")
            )
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            out.writestr(info, (SOURCE / name).read_bytes())
    return data.getvalue()


def metadata(family):
    return dict(
        name=f"{family}_uboot_ota_kit.zip",
        version=VERSION,
        download_path=f"/api/recovery/kits/{family}/{VERSION}/download",
        sha256=sha256(archive(family)).hexdigest(),
        runtime="Python >=3.11",
        entrypoint="xv.py" if family == "qm10xv" else "ota.py",
    )
