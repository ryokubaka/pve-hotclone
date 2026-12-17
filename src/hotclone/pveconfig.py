"""Read and write Proxmox VM config files.

The live-clone path creates a target config by copying the source config and
rewriting the VM-specific fields: VMID, name, description, disk volumes, NIC
overrides, SMBIOS UUID, and VM generation ID. It also rewrites the source
config after an external snapshot so a restart uses the new disk overlay.
"""

from __future__ import annotations

import os
import re
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from hotclone import locks
from hotclone.errors import HostError, ValidationError
from hotclone.plan import CloneTarget

CONFIG_DIR = Path("/etc/pve/qemu-server")
PVE_CONFIG_GID = 33  # www-data
PVE_CONFIG_MODE = 0o640
DISK_KEY_RE = re.compile(r"^(?:virtio|scsi|sata|ide)\d+$")
SPECIAL_DISK_KEYS = {"efidisk0", "tpmstate0"}
NIC_KEY_RE = re.compile(r"^net\d+$")
SKIP_COPY_KEYS = {
    "parent",
    "lock",
    "runningmachine",
    "runningcpu",
    "digest",
    "pending",
}
COMMENT_PREFIX = "#"
SECTION_PREFIX = "["


def config_path(vmid: int) -> Path:
    return CONFIG_DIR / f"{vmid}.conf"


def read_config(vmid: int) -> dict[str, str]:
    """Read the main section of a VM config. Pending changes are ignored."""
    path = config_path(vmid)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise HostError(f"cannot read VM {vmid} config {path}: {exc}") from exc

    config: dict[str, str] = {}
    in_pending = False
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith(COMMENT_PREFIX):
            continue
        if stripped.startswith(SECTION_PREFIX):
            in_pending = stripped == "[PENDING]"
            continue
        if in_pending:
            continue
        key, sep, value = stripped.partition(":")
        if not sep:
            continue
        config[key.strip()] = value.strip()
    return config


def encode_text(text: str) -> str:
    """Encode a VM description the way Proxmox stores it.

    Proxmox keeps the description in ``#`` comment lines and encodes control
    characters, non-ASCII bytes, ``:`` and ``%`` (see PVE::Tools::encode_text).
    """
    out: list[str] = []
    for ch in text:
        code = ord(ch)
        if code < 0x20 or code > 0x7E or ch in ":%%":
            for byte in ch.encode("utf-8"):
                out.append(f"%{byte:02X}")
        else:
            out.append(ch)
    return "".join(out)


def decode_text(text: str) -> str:
    return unquote(text)


def read_description(vmid: int) -> str:
    """Return the VM description stored in the config's comment lines."""
    path = config_path(vmid)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise HostError(f"cannot read VM {vmid} config {path}: {exc}") from exc

    parts: list[str] = []
    for line in text.splitlines():
        if line.startswith(SECTION_PREFIX):
            break
        if line.startswith(COMMENT_PREFIX):
            parts.append(decode_text(line[1:]))
    return "\n".join(parts).rstrip()


def write_config(vmid: int, config: dict[str, str]) -> None:
    """Write a VM config atomically, preserving ownership and mode.

    The description is written as Proxmox comment lines so the API returns the
    decoded text and the dynamic inventory can read the VM's range groups.
    """
    path = config_path(vmid)
    description = config.get("description")
    lines: list[str] = []
    if description:
        for line in description.split("\n"):
            lines.append(f"{COMMENT_PREFIX}{encode_text(line)}")
    for key, value in config.items():
        if key == "description":
            continue
        lines.append(f"{key}: {value}")
    with locks.pve_config_lock(vmid):
        _write_text(path, "\n".join(lines) + "\n")


def disk_keys(config: dict[str, str]) -> list[str]:
    keys: list[str] = []
    for key in config:
        if DISK_KEY_RE.match(key) or key in SPECIAL_DISK_KEYS:
            keys.append(key)
    return keys


def disk_volume(value: str) -> str | None:
    volume = value.split(",", 1)[0].strip()
    if not volume or volume == "none":
        return None
    return volume


def replace_disk_volume(value: str, new_volume: str) -> str:
    parts = value.split(",")
    parts[0] = new_volume
    return ",".join(parts)


def nic_keys(config: dict[str, str]) -> list[str]:
    return sorted(
        (key for key in config if NIC_KEY_RE.match(key)),
        key=lambda key: int(key[3:]),
    )


def build_target_config(
    source_vmid: int,
    target: CloneTarget,
    target_disks: dict[str, str],
) -> dict[str, str]:
    """Build a target VM config from the source config and plan overrides."""
    source = read_config(source_vmid)
    out: dict[str, str] = {}

    for key, value in source.items():
        if key in SKIP_COPY_KEYS:
            continue
        if key.startswith("unused"):
            continue
        if DISK_KEY_RE.match(key) or key in SPECIAL_DISK_KEYS:
            new_volume = target_disks.get(key)
            if new_volume is None:
                # Keep non-volume entries such as `ide2: none,media=cdrom`.
                if disk_volume(value) is None:
                    out[key] = value
                continue
            out[key] = replace_disk_volume(value, new_volume)
            continue
        if NIC_KEY_RE.match(key):
            continue
        out[key] = value

    out["name"] = target.name
    description = target.description or read_description(source_vmid)
    if description:
        out["description"] = description
    else:
        out.pop("description", None)
    if target.onboot is not None:
        out["onboot"] = str(target.onboot)

    # New machine identity: never reuse the source's SMBIOS UUID or VMGenID.
    out["smbios1"] = f"uuid={uuid.uuid4()}"
    out["vmgenid"] = str(uuid.uuid4())

    source_nics = nic_keys(source)
    for index, nic in enumerate(target.net):
        out[f"net{index}"] = _net_value(nic)
    for index in range(len(target.net), len(source_nics)):
        out[f"net{index}"] = _copy_nic(source[f"net{index}"])

    return out


def rewrite_disk_volumes(vmid: int, replacements: dict[str, str]) -> None:
    """Point disk entries at new volumes, keeping their options.

    Used for the source after the freeze, and for both VMs after
    normalization. This is a line edit rather than a full rewrite: comments,
    ``[PENDING]`` entries and any keys hotclone does not understand are
    preserved.
    """
    with locks.pve_config_lock(vmid):
        _rewrite_disk_volumes_locked(vmid, replacements)


def _rewrite_disk_volumes_locked(vmid: int, replacements: dict[str, str]) -> None:
    path = config_path(vmid)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise HostError(f"cannot read VM {vmid} config {path}: {exc}") from exc

    lines = text.splitlines(keepends=True)
    in_pending = False
    changed: set[str] = set()
    for index, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith(SECTION_PREFIX):
            in_pending = stripped == "[PENDING]"
            continue
        if in_pending:
            continue
        key, sep, value = stripped.partition(":")
        key = key.strip()
        if not sep or key not in replacements:
            continue
        ending = "\n" if line.endswith("\n") else ""
        lines[index] = (
            f"{key}: {replace_disk_volume(value.strip(), replacements[key])}{ending}"
        )
        changed.add(key)

    missing = set(replacements) - changed
    if missing:
        raise ValidationError(
            f"VM {vmid} has no disk(s) {', '.join(sorted(missing))}"
        )

    _write_text(path, "".join(lines))


def _write_text(path: Path, text: str) -> None:
    """Replace ``path`` atomically with ``text``.

    The temporary file is created owner-only and never through a symlink, and
    gets its final owner and mode before any content is written. A new config
    gets Proxmox's ``root:www-data`` ``0640``: pveproxy and pvedaemon run as
    www-data and must read it. An existing config keeps its owner and mode.
    """
    tmp = path.with_name(f".{path.name}.hotclone.tmp")
    try:
        try:
            st = path.stat()
            uid, gid, mode = st.st_uid, st.st_gid, st.st_mode & 0o777
        except FileNotFoundError:
            uid, gid, mode = 0, PVE_CONFIG_GID, PVE_CONFIG_MODE
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            os.fchown(handle.fileno(), uid, gid)
            os.fchmod(handle.fileno(), mode)
            handle.write(text)
        os.replace(tmp, path)
    except OSError as exc:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise HostError(f"cannot write VM config {path}: {exc}") from exc


def _net_value(nic: Any) -> str:
    parts: list[str] = []
    if nic.mac:
        parts.append(f"{nic.model}={nic.mac}")
    else:
        parts.append(nic.model)
    parts.append(f"bridge={nic.bridge}")
    if nic.tag is not None:
        parts.append(f"tag={nic.tag}")
    return ",".join(parts)


def _copy_nic(value: str) -> str:
    return value
