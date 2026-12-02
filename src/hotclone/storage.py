"""Storage detection and plan checks.

v0.1.0 supports directory storage with qcow2. The interface is explicit so
lvmthin, zfspool, and rbd can be added without changing the orchestrator.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hotclone import proxmox
from hotclone.errors import HostError
from hotclone.plan import ClonePlan

HELPER_ENV = "HOTCLONE_HELPER"
INSTALLED_HELPER = Path("/usr/local/lib/hotclone/start-incoming.pl")
REPO_HELPER = Path(__file__).resolve().parents[2] / "scripts" / "hotclone-start-incoming.pl"

SNAPSHOT_CAPABLE_TYPES = {"dir", "lvmthin", "zfspool", "rbd", "btrfs"}
SUPPORTED_TYPES = {"dir"}


@dataclass
class StorageInfo:
    name: str
    type: str
    path: str | None
    content: str
    active: bool
    snapshot_capable: bool
    supported: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "type": self.type,
            "path": self.path,
            "content": self.content,
            "active": self.active,
            "snapshot_capable": self.snapshot_capable,
            "supported": self.supported,
        }


def _storage_tables() -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    configs = {str(item.get("storage")): item for item in proxmox.storage_config()}
    statuses = {str(item.get("name")): item for item in proxmox.storage_status()}
    return configs, statuses


def _storage_info(cfg: dict[str, Any], status: dict[str, Any]) -> StorageInfo:
    name = str(cfg.get("storage") or "")
    storage_type = str(cfg.get("type") or "")
    content = str(cfg.get("content") or "")
    return StorageInfo(
        name=name,
        type=storage_type,
        path=cfg.get("path"),
        content=content,
        active=status.get("status") == "active",
        snapshot_capable=storage_type in SNAPSHOT_CAPABLE_TYPES,
        supported=storage_type in SUPPORTED_TYPES and "images" in content.split(","),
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


def validate_plan_storage(plan: ClonePlan, *, require_instant: bool) -> list[str]:
    warnings: list[str] = []
    storage_names = {plan.storage}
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
            raise HostError(
                f"storage {name!r} is {info.type}; v0.1.0 supports directory storage with images"
            )
        if not info.snapshot_capable:
            raise HostError(f"storage {name!r} does not support snapshots")

    if require_instant:
        if not instant_available():
            raise HostError(
                "instant mode requires the incoming-migration helper; "
                "run install.sh, or use --mode baseline."
            )
    return warnings
