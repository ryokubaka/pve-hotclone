"""Storage backends and plan checks.

A backend describes what the live clone can do on one Proxmox storage type:
whether the storage can hold the qcow2 overlay files the clone creates, where
those files go, and how their volume IDs are written. The orchestrator in
``hotclone.qemu_instant`` asks the backend instead of assuming directory
storage.

Supported types are listed in ``BACKENDS``. Other types are reported by
``hotclone check`` with the reason they are not supported.

Block storages such as LVM-thin cannot hold overlay files. Their disks are
frozen onto overlays in a scratch file storage, and ``hotclone.normalize``
moves each VM back onto a native volume after the clone (``normalizes``).
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar

from hotclone import lvm, proxmox
from hotclone.errors import HostError
from hotclone.plan import ClonePlan

HELPER_ENV = "HOTCLONE_HELPER"
INSTALLED_HELPER = Path("/usr/local/lib/hotclone/start-incoming.pl")
REPO_HELPER = Path(__file__).resolve().parents[2] / "scripts" / "hotclone-start-incoming.pl"

SNAPSHOT_CAPABLE_TYPES = {"dir", "cifs", "nfs", "lvmthin", "zfspool", "rbd", "btrfs"}


def _images_subdir(cfg: dict[str, Any]) -> str:
    """The directory under the storage path that holds VM disk images.

    Proxmox uses ``content-dirs`` ``images`` when set, else ``images``
    (``PVE::Storage::Plugin::get_subdir``). ``pvesh`` returns ``content-dirs``
    as an object; ``storage.cfg`` writes it as ``images=vms,iso=iso``.
    """
    problem = _content_dirs_problem(cfg)
    if problem:
        raise HostError(f"storage {cfg.get('storage')!r}: {problem}")
    return _configured_images_subdir(cfg)


def _configured_images_subdir(cfg: dict[str, Any]) -> str:
    raw = cfg.get("content-dirs")
    if isinstance(raw, Mapping):
        dirs = {str(key): str(value) for key, value in raw.items()}
    else:
        dirs = {}
        for item in str(raw or "").split(","):
            key, sep, value = item.partition("=")
            if sep:
                dirs[key.strip()] = value.strip()
    return dirs.get("images", "images")


def _content_dirs_problem(cfg: dict[str, Any]) -> str | None:
    subdir = _configured_images_subdir(cfg)
    if not subdir or subdir.startswith("/") or "\\" in subdir or ".." in subdir.split("/"):
        return f"unsafe content-dirs images value {subdir!r}"
    return None


class StorageBackend:
    """What the live clone needs from one Proxmox storage type."""

    types: ClassVar[frozenset[str]] = frozenset()
    holds_overlay_files: ClassVar[bool] = False
    normalizes: ClassVar[bool] = False

    def unsupported_reason(self, cfg: dict[str, Any]) -> str | None:
        """Why this storage cannot be used, or ``None`` when it can."""
        if "images" not in str(cfg.get("content") or "").split(","):
            return "content does not include VM disk images"
        return None

    def overlay_dir(self, cfg: dict[str, Any], vmid: int) -> Path:
        raise HostError(f"storage {cfg.get('storage')!r} cannot hold qcow2 overlay files")

    def volume_id(self, storage: str, vmid: int, filename: str) -> str:
        raise HostError(f"storage {storage!r} cannot hold qcow2 overlay files")

    def capacity_problem(self, cfg: dict[str, Any]) -> str | None:
        """Why a clone should not start on this storage right now, if any."""
        return None


class FileBackend(StorageBackend):
    """A storage that holds image files under ``<path>/<images subdir>/<vmid>/``.

    The images subdirectory is ``images`` unless the storage sets
    ``content-dirs``.
    """

    holds_overlay_files = True

    def unsupported_reason(self, cfg: dict[str, Any]) -> str | None:
        reason = super().unsupported_reason(cfg)
        if reason:
            return reason
        if not cfg.get("path"):
            return "has no path"
        return _content_dirs_problem(cfg)

    def overlay_dir(self, cfg: dict[str, Any], vmid: int) -> Path:
        return Path(str(cfg["path"])) / _images_subdir(cfg) / str(vmid)

    def volume_id(self, storage: str, vmid: int, filename: str) -> str:
        return f"{storage}:{vmid}/{filename}"


class DirBackend(FileBackend):
    types = frozenset({"dir"})


class NetworkFileBackend(FileBackend):
    """CIFS and NFS storages: directory storages on a mount Proxmox manages.

    Proxmox mounts them at ``/mnt/pve/<storage>`` unless ``path`` is set.
    QEMU's image locks become SMB or NFS byte-range locks there; the source and
    every target open the frozen image read-only with shared locks.
    """

    types = frozenset({"cifs", "nfs"})
    mount_root = Path("/mnt/pve")

    def unsupported_reason(self, cfg: dict[str, Any]) -> str | None:
        return StorageBackend.unsupported_reason(self, cfg) or _content_dirs_problem(cfg)

    def overlay_dir(self, cfg: dict[str, Any], vmid: int) -> Path:
        root = Path(str(cfg.get("path") or self.mount_root / str(cfg["storage"])))
        return root / _images_subdir(cfg) / str(vmid)


@dataclass
class NativeDisk:
    """A target disk on a block storage, created after the clone."""

    storage: str
    volume: str
    vg: str
    lv: str

    @property
    def path(self) -> str:
        return f"/dev/{self.vg}/{self.lv}"


class LvmBackend(StorageBackend):
    """Thick LVM: one LV per disk, no overlay files.

    A target disk gets a newly allocated LV in the source disk's volume group
    and the whole disk is copied onto it (``mirror_sync`` ``full``), like
    ``qm clone --full``, after the clone and while both VMs run.
    """

    types = frozenset({"lvm"})
    normalizes = True
    allocates = True
    mirror_sync = "full"

    def unsupported_reason(self, cfg: dict[str, Any]) -> str | None:
        reason = super().unsupported_reason(cfg)
        if reason:
            return reason
        if not cfg.get("vgname"):
            return "has no vgname"
        return None

    def lv_name(self, volume: str) -> str:
        # Linked clones use "base-100-disk-0/vm-111-disk-0"; the LV is the last part.
        _, _, volname = volume.partition(":")
        return lvm.check_name(volname.rsplit("/", 1)[-1], "logical volume")

    def native_disk(self, cfg: dict[str, Any], storage: str, vmid: int, index: int) -> NativeDisk:
        lv = f"vm-{vmid}-disk-{index}"
        return NativeDisk(storage=storage, volume=f"{storage}:{lv}", vg=str(cfg["vgname"]), lv=lv)

    def provision(self, disk: NativeDisk, origin_volume: str, size_bytes: int) -> None:
        lvm.create(disk.vg, disk.lv, size_bytes)

    def space_problem(self, cfg: dict[str, Any], needed_bytes: int) -> str | None:
        """Why ``needed_bytes`` of new LVs would not fit, if they would not."""
        vg = str(cfg["vgname"])
        free = lvm.vg_free_bytes(vg)
        if free is None:
            return f"volume group {vg} not found"
        if needed_bytes > free:
            return f"volume group {vg} has {free} bytes free; the clone needs {needed_bytes}"
        return None


class LvmThinBackend(LvmBackend):
    """LVM-thin: raw thin LVs, no overlay files.

    A target disk becomes a thin snapshot of the frozen source LV in the same
    pool, so it lives in the source disk's storage whatever the plan's storage
    says. ``mirror_sync`` is ``top``: the snapshot already holds the frozen
    data, so only the target's own writes are copied onto it.
    """

    types = frozenset({"lvmthin"})
    allocates = False
    mirror_sync = "top"
    pool_full_percent = 90.0

    def unsupported_reason(self, cfg: dict[str, Any]) -> str | None:
        reason = super().unsupported_reason(cfg)
        if reason:
            return reason
        if not cfg.get("thinpool"):
            return "has no thinpool"
        return None

    def provision(self, disk: NativeDisk, origin_volume: str, size_bytes: int) -> None:
        lvm.thin_snapshot(disk.vg, self.lv_name(origin_volume), disk.lv)

    def space_problem(self, cfg: dict[str, Any], needed_bytes: int) -> str | None:
        return None

    def capacity_problem(self, cfg: dict[str, Any]) -> str | None:
        vg, pool = str(cfg["vgname"]), str(cfg["thinpool"])
        info = lvm.lv_info(vg, pool)
        if info is None:
            return f"thin pool {vg}/{pool} not found"
        for label, value in (("data", info.data_percent), ("metadata", info.metadata_percent)):
            if value is not None and value >= self.pool_full_percent:
                return (
                    f"thin pool {vg}/{pool} {label} is {value:.1f}% full "
                    f"(limit {self.pool_full_percent:.0f}%)"
                )
        return None


BACKENDS: dict[str, StorageBackend] = {
    storage_type: backend
    for backend in (DirBackend(), NetworkFileBackend(), LvmBackend(), LvmThinBackend())
    for storage_type in backend.types
}


def backend_for(storage_type: str) -> StorageBackend | None:
    return BACKENDS.get(storage_type)


def supported_types() -> list[str]:
    return sorted(BACKENDS)


@dataclass
class StorageInfo:
    name: str
    type: str
    path: str | None
    content: str
    active: bool
    snapshot_capable: bool
    supported: bool
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "type": self.type,
            "path": self.path,
            "content": self.content,
            "active": self.active,
            "snapshot_capable": self.snapshot_capable,
            "supported": self.supported,
            "reason": self.reason,
        }


@dataclass
class OverlayLocation:
    """Where the clone writes qcow2 overlay files for one storage."""

    storage: str
    backend: StorageBackend
    cfg: dict[str, Any]

    def image_dir(self, vmid: int) -> Path:
        return self.backend.overlay_dir(self.cfg, vmid)

    def volume_id(self, vmid: int, filename: str) -> str:
        return self.backend.volume_id(self.storage, vmid, filename)

    def overlay_path(self, vmid: int, filename: str) -> Path:
        """Where overlay ``filename`` of ``vmid`` goes, as Proxmox resolves it.

        The path must match ``pvesm path`` for the volume ID written to the VM
        config, or the VM would not start; check before creating anything.
        """
        path = self.image_dir(vmid) / filename
        volume = self.volume_id(vmid, filename)
        resolved = Path(proxmox.volume_path(volume))
        if resolved != path:
            raise HostError(
                f"storage {self.storage!r}: Proxmox resolves {volume} to {resolved}, "
                f"not {path}; check the storage's path and content-dirs"
            )
        return path


def _storage_tables() -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    configs = {str(item.get("storage")): item for item in proxmox.storage_config()}
    statuses = {str(item.get("name")): item for item in proxmox.storage_status()}
    return configs, statuses


def _unsupported_reason(cfg: dict[str, Any]) -> str | None:
    storage_type = str(cfg.get("type") or "")
    backend = backend_for(storage_type)
    if backend is None:
        return f"type {storage_type} is not supported (supported: {', '.join(supported_types())})"
    return backend.unsupported_reason(cfg)


def _storage_info(cfg: dict[str, Any], status: dict[str, Any]) -> StorageInfo:
    storage_type = str(cfg.get("type") or "")
    reason = _unsupported_reason(cfg)
    return StorageInfo(
        name=str(cfg.get("storage") or ""),
        type=storage_type,
        path=cfg.get("path"),
        content=str(cfg.get("content") or ""),
        active=status.get("status") == "active",
        snapshot_capable=storage_type in SNAPSHOT_CAPABLE_TYPES,
        supported=reason is None,
        reason=reason,
    )


def storage_info(name: str) -> StorageInfo | None:
    configs, statuses = _storage_tables()
    cfg = configs.get(name)
    if not cfg:
        return None
    return _storage_info(cfg, statuses.get(name, {}))


def all_storage() -> list[StorageInfo]:
    configs, statuses = _storage_tables()
    out: list[StorageInfo] = []
    for name, cfg in configs.items():
        if name:
            out.append(_storage_info(cfg, statuses.get(name, {})))
    return out


def resolve(name: str) -> tuple[StorageBackend, dict[str, Any]]:
    """Return the backend and config of a usable storage."""
    configs, _ = _storage_tables()
    cfg = configs.get(name)
    if cfg is None:
        raise HostError(f"storage {name!r} does not exist")
    reason = _unsupported_reason(cfg)
    if reason:
        raise HostError(f"storage {name!r} cannot be used for a live clone: {reason}")
    backend = backend_for(str(cfg.get("type") or ""))
    assert backend is not None
    return backend, cfg


def overlay_location(name: str) -> OverlayLocation:
    """Resolve where overlay files for storage ``name`` go."""
    backend, cfg = resolve(name)
    if not backend.holds_overlay_files:
        raise HostError(f"storage {name!r} ({cfg.get('type')}) cannot hold qcow2 overlay files")
    return OverlayLocation(storage=name, backend=backend, cfg=cfg)


def scratch_location(scratch_storage: str | None, plan_storage: str) -> OverlayLocation:
    """Pick the file storage for temporary overlays of block-storage disks.

    An explicit ``scratch_storage`` must hold files. Otherwise use the plan
    storage when it holds files, then ``local``, then any other active file
    storage with VM disk images.
    """
    if scratch_storage:
        return overlay_location(scratch_storage)
    configs, statuses = _storage_tables()
    others = sorted(name for name in configs if name not in {plan_storage, "local"})
    for name in [plan_storage, "local", *others]:
        cfg = configs.get(name)
        if cfg is None or statuses.get(name, {}).get("status") != "active":
            continue
        backend = backend_for(str(cfg.get("type") or ""))
        if backend is None or not backend.holds_overlay_files or _unsupported_reason(cfg):
            continue
        return OverlayLocation(storage=name, backend=backend, cfg=cfg)
    raise HostError(
        "no active file storage with VM disk images for temporary overlays; "
        "set scratch_storage in the plan (hotclone plan --scratch-storage)"
    )


def incoming_helper_path() -> Path | None:
    """Locate the incoming-migration helper without raising."""
    override = os.environ.get(HELPER_ENV)
    candidates = [Path(override)] if override else []
    candidates += [INSTALLED_HELPER, REPO_HELPER]
    for path in candidates:
        if path.is_file():
            return path
    return None


def instant_available() -> bool:
    """Instant mode needs the incoming-migration helper on this host."""
    return incoming_helper_path() is not None


def validate_plan_storage(
    plan: ClonePlan,
    *,
    require_instant: bool,
    source_storages: set[str] | None = None,
) -> list[str]:
    """Check every target storage and every storage that holds a source disk."""
    warnings: list[str] = []
    storage_names = {plan.storage} | set(source_storages or ())
    for target in plan.targets:
        if target.storage:
            storage_names.add(target.storage)

    configs, statuses = _storage_tables()
    needs_scratch = False
    for name in sorted(storage_names):
        cfg = configs.get(name)
        if cfg is None:
            raise HostError(f"storage {name!r} does not exist on this node")
        info = _storage_info(cfg, statuses.get(name, {}))
        if not info.active:
            raise HostError(f"storage {name!r} is not active")
        if not info.supported:
            raise HostError(f"storage {name!r} ({info.type}) cannot be used for a live clone: {info.reason}")
        backend = backend_for(info.type)
        assert backend is not None
        problem = backend.capacity_problem(cfg)
        if problem:
            raise HostError(f"storage {name!r}: {problem}")
        if backend.normalizes and name in (source_storages or ()):
            needs_scratch = True

    if needs_scratch:
        scratch = scratch_location(plan.scratch_storage, plan.storage)
        info = _storage_info(scratch.cfg, statuses.get(scratch.storage, {}))
        if not info.active:
            raise HostError(f"scratch storage {scratch.storage!r} is not active")

    if require_instant:
        if not instant_available():
            raise HostError(
                "instant mode requires the incoming-migration helper; "
                "run install.sh, or use --mode baseline."
            )
    return warnings
