"""Storage backends and plan checks.

A backend describes what the live clone can do on one Proxmox storage type:
whether the storage can hold the qcow2 overlay files the clone creates, where
those files go, and how their volume IDs are written. The orchestrator in
``hotclone.qemu_instant`` asks the backend instead of assuming directory
storage.

Supported types are listed in ``BACKENDS``. Other types are reported by
``hotclone check`` with the reason they are not supported.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar

from hotclone import proxmox
from hotclone.errors import HostError
from hotclone.plan import ClonePlan

HELPER_ENV = "HOTCLONE_HELPER"
INSTALLED_HELPER = Path("/usr/local/lib/hotclone/start-incoming.pl")
REPO_HELPER = Path(__file__).resolve().parents[2] / "scripts" / "hotclone-start-incoming.pl"

SNAPSHOT_CAPABLE_TYPES = {"dir", "cifs", "nfs", "lvmthin", "zfspool", "rbd", "btrfs"}


class StorageBackend:
    """What the live clone needs from one Proxmox storage type."""

    types: ClassVar[frozenset[str]] = frozenset()

    def unsupported_reason(self, cfg: dict[str, Any]) -> str | None:
        """Why this storage cannot be used, or ``None`` when it can."""
        if "images" not in str(cfg.get("content") or "").split(","):
            return "content does not include VM disk images"
        return None

    def overlay_dir(self, cfg: dict[str, Any], vmid: int) -> Path:
        raise HostError(f"storage {cfg.get('storage')!r} cannot hold qcow2 overlay files")

    def volume_id(self, storage: str, vmid: int, filename: str) -> str:
        raise HostError(f"storage {storage!r} cannot hold qcow2 overlay files")


class FileBackend(StorageBackend):
    """A storage that holds image files under ``<path>/images/<vmid>/``."""

    def unsupported_reason(self, cfg: dict[str, Any]) -> str | None:
        reason = super().unsupported_reason(cfg)
        if reason:
            return reason
        if not cfg.get("path"):
            return "has no path"
        return None

    def overlay_dir(self, cfg: dict[str, Any], vmid: int) -> Path:
        return Path(str(cfg["path"])) / "images" / str(vmid)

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
        return StorageBackend.unsupported_reason(self, cfg)

    def overlay_dir(self, cfg: dict[str, Any], vmid: int) -> Path:
        root = Path(str(cfg.get("path") or self.mount_root / str(cfg["storage"])))
        return root / "images" / str(vmid)


BACKENDS: dict[str, StorageBackend] = {
    storage_type: backend
    for backend in (DirBackend(), NetworkFileBackend())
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


def overlay_location(name: str) -> OverlayLocation:
    """Resolve where overlay files for storage ``name`` go."""
    configs, _ = _storage_tables()
    cfg = configs.get(name)
    if cfg is None:
        raise HostError(f"storage {name!r} does not exist")
    reason = _unsupported_reason(cfg)
    if reason:
        raise HostError(f"storage {name!r} cannot be used for a live clone: {reason}")
    backend = backend_for(str(cfg.get("type") or ""))
    assert backend is not None
    return OverlayLocation(storage=name, backend=backend, cfg=cfg)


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
    for name in sorted(storage_names):
        cfg = configs.get(name)
        if cfg is None:
            raise HostError(f"storage {name!r} does not exist on this node")
        info = _storage_info(cfg, statuses.get(name, {}))
        if not info.active:
            raise HostError(f"storage {name!r} is not active")
        if not info.supported:
            raise HostError(f"storage {name!r} ({info.type}) cannot be used for a live clone: {info.reason}")

    if require_instant:
        if not instant_available():
            raise HostError(
                "instant mode requires the incoming-migration helper; "
                "run install.sh, or use --mode baseline."
            )
    return warnings
