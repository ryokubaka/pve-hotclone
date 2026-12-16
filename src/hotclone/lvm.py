"""Small wrappers around the LVM tools.

Every call uses an argument list. Volume group and LV names come from Proxmox
storage config and volume IDs, and are checked against LVM's name rules before
use.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

from hotclone import proxmox
from hotclone.errors import HostError

LV_NAME_RE = re.compile(r"^[A-Za-z0-9+_.][A-Za-z0-9+_.-]{0,127}$")


@dataclass
class LogicalVolume:
    vg: str
    name: str
    attr: str
    size_bytes: int
    pool: str
    data_percent: float | None
    metadata_percent: float | None

    @property
    def path(self) -> str:
        return f"/dev/{self.vg}/{self.name}"

    @property
    def active(self) -> bool:
        return len(self.attr) > 4 and self.attr[4] == "a"


def check_name(name: str, what: str) -> str:
    if not LV_NAME_RE.match(name) or name in {".", ".."}:
        raise HostError(f"invalid LVM {what} name {name!r}")
    return name


def lv_info(vg: str, name: str) -> LogicalVolume | None:
    """Return one LV, or ``None`` when it does not exist."""
    check_name(vg, "volume group")
    check_name(name, "logical volume")
    proc = proxmox.run(
        [
            "lvs",
            "--reportformat",
            "json",
            "--units",
            "b",
            "--nosuffix",
            "-o",
            "vg_name,lv_name,lv_attr,lv_size,pool_lv,data_percent,metadata_percent",
            f"{vg}/{name}",
        ],
        check=False,
    )
    if proc.returncode != 0:
        return None
    try:
        rows = json.loads(proc.stdout)["report"][0]["lv"]
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise HostError(f"could not parse lvs output for {vg}/{name}") from exc
    if not rows:
        return None
    row = rows[0]
    return LogicalVolume(
        vg=str(row.get("vg_name") or vg),
        name=str(row.get("lv_name") or name),
        attr=str(row.get("lv_attr") or ""),
        size_bytes=_int(row.get("lv_size")),
        pool=str(row.get("pool_lv") or ""),
        data_percent=_percent(row.get("data_percent")),
        metadata_percent=_percent(row.get("metadata_percent")),
    )


def thin_snapshot(vg: str, origin: str, name: str) -> LogicalVolume:
    """Create an active, writable thin snapshot ``name`` of ``vg/origin``.

    Thin snapshots share blocks with their origin inside the pool and stay
    valid when the origin is removed. ``--setactivationskip n`` lets Proxmox
    activate the new LV like any other disk.
    """
    check_name(vg, "volume group")
    check_name(origin, "logical volume")
    check_name(name, "logical volume")
    proxmox.run(
        [
            "lvcreate",
            "--snapshot",
            "--name",
            name,
            "--setactivationskip",
            "n",
            "--activate",
            "y",
            f"{vg}/{origin}",
        ],
        timeout=120,
    )
    created = lv_info(vg, name)
    if created is None:
        raise HostError(f"lvcreate did not create {vg}/{name}")
    return created


def create(vg: str, name: str, size_bytes: int) -> LogicalVolume:
    """Allocate an active thick LV of at least ``size_bytes`` (LVM rounds up to an extent)."""
    check_name(vg, "volume group")
    check_name(name, "logical volume")
    if size_bytes <= 0:
        raise HostError(f"invalid size {size_bytes} for {vg}/{name}")
    proxmox.run(
        [
            "lvcreate",
            "--name",
            name,
            "--size",
            f"{size_bytes}b",
            "--activate",
            "y",
            "--wipesignatures",
            "y",
            "--yes",
            vg,
        ],
        timeout=120,
    )
    created = lv_info(vg, name)
    if created is None:
        raise HostError(f"lvcreate did not create {vg}/{name}")
    return created


def vg_free_bytes(vg: str) -> int | None:
    """Free space in a volume group, or ``None`` when it does not exist."""
    check_name(vg, "volume group")
    proc = proxmox.run(
        ["vgs", "--reportformat", "json", "--units", "b", "--nosuffix", "-o", "vg_free", vg],
        check=False,
    )
    if proc.returncode != 0:
        return None
    try:
        rows = json.loads(proc.stdout)["report"][0]["vg"]
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise HostError(f"could not parse vgs output for {vg}") from exc
    return _int(rows[0].get("vg_free")) if rows else None


def activate(vg: str, name: str) -> None:
    """Activate an LV (needed offline, where no running VM holds it open)."""
    check_name(vg, "volume group")
    check_name(name, "logical volume")
    proxmox.run(["lvchange", "--activate", "y", "--ignoreactivationskip", f"{vg}/{name}"], timeout=120)


def remove(vg: str, name: str) -> None:
    check_name(vg, "volume group")
    check_name(name, "logical volume")
    proxmox.run(["lvremove", "--yes", f"{vg}/{name}"], timeout=120)


def _int(value: object) -> int:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return 0


def _percent(value: object) -> float | None:
    if value in (None, ""):
        return None
    try:
        return float(str(value))
    except ValueError:
        return None
