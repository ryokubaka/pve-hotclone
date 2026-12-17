"""Clone plan model, validation, and generation."""

from __future__ import annotations

import json
import random
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from hotclone import proxmox
from hotclone.errors import ValidationError

NODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
STORAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
POOL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
BRIDGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
MAC_RE = re.compile(r"^([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$")
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

ALLOWED_MODELS = {"virtio", "e1000", "e1000e", "rtl8139", "vmxnet3"}
ALLOWED_MODES = {"baseline", "instant"}


@dataclass
class NetOverride:
    model: str = "virtio"
    bridge: str = ""
    tag: int | None = None
    mac: str | None = None

    def validate(self, where: str) -> None:
        if self.model not in ALLOWED_MODELS:
            raise ValidationError(f"{where}: unsupported NIC model {self.model!r}")
        if not BRIDGE_RE.match(self.bridge):
            raise ValidationError(f"{where}: invalid bridge {self.bridge!r}")
        if self.tag is not None and not (1 <= int(self.tag) <= 4094):
            raise ValidationError(f"{where}: VLAN tag must be 1..4094")
        if self.mac is not None and not MAC_RE.match(self.mac):
            raise ValidationError(f"{where}: invalid MAC {self.mac!r}")

    @classmethod
    def from_dict(cls, data: Any, where: str) -> "NetOverride":
        if not isinstance(data, dict):
            raise ValidationError(f"{where}: net entry must be an object")
        allowed = {"model", "bridge", "tag", "mac"}
        unknown = set(data) - allowed
        if unknown:
            raise ValidationError(f"{where}: unknown net keys {sorted(unknown)}")
        nic = cls(
            model=str(data.get("model", "virtio")),
            bridge=str(data.get("bridge", "")),
            tag=data.get("tag"),
            mac=data.get("mac"),
        )
        nic.validate(where)
        return nic


@dataclass
class CloneTarget:
    source_vmid: int
    target_vmid: int
    name: str
    description: str = ""
    pool: str | None = None
    storage: str | None = None
    net: list[NetOverride] = field(default_factory=list)
    onboot: int | None = None

    def validate(self, where: str) -> None:
        if int(self.source_vmid) <= 0:
            raise ValidationError(f"{where}: source_vmid must be positive")
        if int(self.target_vmid) <= 0:
            raise ValidationError(f"{where}: target_vmid must be positive")
        if self.source_vmid == self.target_vmid:
            raise ValidationError(f"{where}: source_vmid and target_vmid must differ")
        if not NAME_RE.match(self.name):
            raise ValidationError(f"{where}: invalid target name {self.name!r}")
        if self.pool is not None and not POOL_RE.match(self.pool):
            raise ValidationError(f"{where}: invalid pool {self.pool!r}")
        if self.storage is not None and not STORAGE_RE.match(self.storage):
            raise ValidationError(f"{where}: invalid storage {self.storage!r}")
        if self.onboot is not None and int(self.onboot) not in (0, 1):
            raise ValidationError(f"{where}: onboot must be 0 or 1")
        for index, nic in enumerate(self.net):
            nic.validate(f"{where}.net[{index}]")

    @classmethod
    def from_dict(cls, data: Any, where: str) -> "CloneTarget":
        if not isinstance(data, dict):
            raise ValidationError(f"{where}: target must be an object")
        allowed = {
            "source_vmid",
            "target_vmid",
            "name",
            "description",
            "pool",
            "storage",
            "net",
            "onboot",
        }
        unknown = set(data) - allowed
        if unknown:
            raise ValidationError(f"{where}: unknown target keys {sorted(unknown)}")
        try:
            source_vmid = int(data["source_vmid"])
            target_vmid = int(data["target_vmid"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValidationError(f"{where}: source_vmid and target_vmid are required integers") from exc
        name = str(data.get("name", "")).strip()
        if not name:
            raise ValidationError(f"{where}: name is required")
        net_raw = data.get("net", [])
        if not isinstance(net_raw, list):
            raise ValidationError(f"{where}: net must be an array")
        net = [NetOverride.from_dict(item, f"{where}.net[{i}]") for i, item in enumerate(net_raw)]
        target = cls(
            source_vmid=source_vmid,
            target_vmid=target_vmid,
            name=name,
            description=str(data.get("description", "")),
            pool=data.get("pool"),
            storage=data.get("storage"),
            net=net,
            onboot=data.get("onboot"),
        )
        target.validate(where)
        return target


@dataclass
class ClonePlan:
    node: str
    storage: str
    targets: list[CloneTarget]
    version: int = 1
    atomic: bool = True
    mode: str = "instant"
    scratch_storage: str | None = None

    def validate(self) -> None:
        if self.version != 1:
            raise ValidationError(f"unsupported plan version {self.version}")
        if not NODE_RE.match(self.node):
            raise ValidationError(f"invalid node {self.node!r}")
        if not STORAGE_RE.match(self.storage):
            raise ValidationError(f"invalid storage {self.storage!r}")
        if self.scratch_storage is not None and not STORAGE_RE.match(self.scratch_storage):
            raise ValidationError(f"invalid scratch_storage {self.scratch_storage!r}")
        if self.mode not in ALLOWED_MODES:
            raise ValidationError(f"mode must be one of {sorted(ALLOWED_MODES)}")
        if not self.atomic:
            raise ValidationError("atomic must be true for a set clone")
        if not self.targets:
            raise ValidationError("plan has no targets")

        source_ids: set[int] = set()
        target_ids: set[int] = set()
        for index, target in enumerate(self.targets):
            where = f"targets[{index}]"
            target.validate(where)
            if target.source_vmid in source_ids:
                raise ValidationError(f"{where}: duplicate source_vmid {target.source_vmid}")
            if target.target_vmid in target_ids:
                raise ValidationError(f"{where}: duplicate target_vmid {target.target_vmid}")
            source_ids.add(target.source_vmid)
            target_ids.add(target.target_vmid)

        overlap = source_ids & target_ids
        if overlap:
            raise ValidationError(f"target VMIDs overlap source VMIDs: {sorted(overlap)}")

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["version"] = self.version
        if self.scratch_storage is None:
            data.pop("scratch_storage")
        return data

    @classmethod
    def from_dict(cls, data: Any) -> "ClonePlan":
        if not isinstance(data, dict):
            raise ValidationError("plan must be an object")
        allowed = {"version", "node", "atomic", "mode", "storage", "scratch_storage", "targets"}
        unknown = set(data) - allowed
        if unknown:
            raise ValidationError(f"unknown plan keys {sorted(unknown)}")
        targets_raw = data.get("targets")
        if not isinstance(targets_raw, list):
            raise ValidationError("targets must be an array")
        plan = cls(
            node=str(data.get("node", "")).strip(),
            storage=str(data.get("storage", "")).strip(),
            targets=[CloneTarget.from_dict(item, f"targets[{i}]") for i, item in enumerate(targets_raw)],
            version=int(data.get("version", 1)),
            atomic=bool(data.get("atomic", True)),
            mode=str(data.get("mode", "instant")),
            scratch_storage=_optional_str(data.get("scratch_storage")),
        )
        plan.validate()
        return plan

    def save(self, path: str | Path) -> None:
        Path(path).write_text(json.dumps(self.to_dict(), indent=2) + "\n", encoding="utf-8")

    @classmethod
    def load(cls, path: str | Path) -> "ClonePlan":
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        except OSError as exc:
            raise ValidationError(f"cannot read plan {path}: {exc}") from exc
        except json.JSONDecodeError as exc:
            raise ValidationError(f"plan {path} is not valid JSON: {exc}") from exc
        return cls.from_dict(data)


def build_plan(
    source_vmids: list[int],
    target_vmids: list[int],
    *,
    node: str,
    storage: str,
    mode: str = "instant",
    name_prefix: str = "",
    name_suffix: str = "",
    bridge: str | None = None,
    tag: int | None = None,
    description: str | None = None,
    pool: str | None = None,
    keep_macs: bool = False,
    scratch_storage: str | None = None,
) -> ClonePlan:
    """Build a plan from source VM configs.

    Target NICs copy the source topology. By default each target NIC gets a
    fresh MAC address, because a clone on the same bridge must not share the
    source's MAC. Pass ``keep_macs=True`` to copy the source MACs instead.
    """
    if len(source_vmids) != len(target_vmids):
        raise ValidationError("source and target lists must have the same length")
    if not source_vmids:
        raise ValidationError("at least one source VMID is required")

    targets: list[CloneTarget] = []
    used_names: set[str] = set()
    used_macs: set[str] = set()
    for source_vmid, target_vmid in zip(source_vmids, target_vmids):
        config = proxmox.vm_config(source_vmid)
        source_name = config.get("name") or f"vm-{source_vmid}"
        name = f"{name_prefix}{source_name}{name_suffix}"
        if name in used_names:
            name = f"{name}-{target_vmid}"
        used_names.add(name)

        source_nics = proxmox.nic_config(config)
        if keep_macs:
            for nic in source_nics:
                if nic.get("mac"):
                    used_macs.add(str(nic["mac"]).upper())

        nics: list[NetOverride] = []
        for nic in source_nics:
            mac = str(nic["mac"]) if nic.get("mac") else None
            if not keep_macs:
                mac = _unique_mac(used_macs)
            nics.append(
                NetOverride(
                    model=str(nic.get("model") or "virtio"),
                    bridge=bridge or str(nic.get("bridge") or ""),
                    tag=tag if tag is not None else nic.get("tag"),
                    mac=mac,
                )
            )

        targets.append(
            CloneTarget(
                source_vmid=source_vmid,
                target_vmid=target_vmid,
                name=name,
                description=description if description is not None else config.get("description", ""),
                pool=pool,
                net=nics,
            )
        )

    plan = ClonePlan(
        node=node,
        storage=storage,
        targets=targets,
        mode=mode,
        scratch_storage=scratch_storage,
    )
    plan.validate()
    return plan


def _optional_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _unique_mac(used: set[str]) -> str:
    rng = random.SystemRandom()
    while True:
        octets = [0xBC, 0x24, 0x11, rng.randrange(0, 256), rng.randrange(0, 256), rng.randrange(0, 256)]
        mac = ":".join(f"{octet:02X}" for octet in octets)
        if mac not in used:
            used.add(mac)
            return mac
