"""Small wrappers around the Proxmox host tools.

The plugin runs on the Proxmox node as root. It uses `qm`, `pvesh`, `pvesm`,
and `qemu-img` directly. No shell strings are used.
"""

from __future__ import annotations

import json
import re
import subprocess
import time
from typing import Any
from urllib.parse import unquote

from hotclone.errors import HostError

VM_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
DISK_KEY_RE = re.compile(r"^(?:virtio|scsi|sata|ide)\d+$")
NIC_KEY_RE = re.compile(r"^net\d+$")
SPECIAL_DISK_KEYS = {"efidisk0", "tpmstate0"}


def run(args: list[str], timeout: int | None = None, check: bool = True) -> subprocess.CompletedProcess[str]:
    """Run a command without a shell. Raise HostError when it fails."""
    try:
        proc = subprocess.run(
            args,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:
        raise HostError(f"missing command: {args[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise HostError(f"command timed out: {' '.join(args)}") from exc

    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise HostError(f"{' '.join(args)} failed ({proc.returncode}): {detail}")
    return proc


def pveversion() -> str:
    proc = run(["pveversion"])
    return proc.stdout.strip()


def qemu_version() -> str:
    proc = run(["qemu-system-x86_64", "--version"])
    return proc.stdout.strip().splitlines()[0] if proc.stdout.strip() else ""


def node_name() -> str:
    proc = run(["hostname", "-s"])
    return proc.stdout.strip()


def storage_status() -> list[dict[str, Any]]:
    proc = run(["pvesm", "status"])
    rows: list[dict[str, Any]] = []
    for line in proc.stdout.splitlines():
        parts = line.split()
        if len(parts) < 7 or parts[0] == "Name":
            continue
        rows.append(
            {
                "name": parts[0],
                "type": parts[1],
                "status": parts[2],
                "total_kib": _int_or_zero(parts[3]),
                "used_kib": _int_or_zero(parts[4]),
                "available_kib": _int_or_zero(parts[5]),
                "used_percent": parts[6],
            }
        )
    return rows


def storage_config() -> list[dict[str, Any]]:
    proc = run(["pvesh", "get", "/storage", "--output-format", "json"])
    data = json.loads(proc.stdout or "[]")
    if isinstance(data, dict):
        data = data.get("data", [])
    return data if isinstance(data, list) else []


def cluster_vms() -> list[dict[str, Any]]:
    proc = run(["pvesh", "get", "/cluster/resources", "--type", "vm", "--output-format", "json"])
    data = json.loads(proc.stdout or "[]")
    if isinstance(data, dict):
        data = data.get("data", [])
    return data if isinstance(data, list) else []


def vm_node(vmid: int) -> str | None:
    for vm in cluster_vms():
        if _int_or_zero(vm.get("vmid")) == vmid:
            return str(vm.get("node") or "")
    return None


def list_vms() -> list[dict[str, Any]]:
    proc = run(["qm", "list"])
    rows: list[dict[str, Any]] = []
    for line in proc.stdout.splitlines():
        match = re.match(
            r"^\s*(\d+)\s+(\S+)\s+(\S+)\s+(\d+)\s+([\d.]+)\s+(\d+)\s*$",
            line,
        )
        if not match:
            continue
        rows.append(
            {
                "vmid": int(match.group(1)),
                "name": match.group(2),
                "status": match.group(3),
                "mem_mb": int(match.group(4)),
                "bootdisk_gb": float(match.group(5)),
                "pid": int(match.group(6)),
            }
        )
    return rows


def vm_exists(vmid: int) -> bool:
    proc = run(["qm", "status", str(vmid)], check=False)
    return proc.returncode == 0


def vm_status(vmid: int) -> str:
    proc = run(["qm", "status", str(vmid)], check=False)
    if proc.returncode != 0:
        return "missing"
    for line in proc.stdout.splitlines():
        if line.startswith("status:"):
            return line.split(":", 1)[1].strip()
    return "unknown"


def vm_config(vmid: int) -> dict[str, str]:
    proc = run(["qm", "config", str(vmid)])
    config: dict[str, str] = {}
    in_pending = False
    for line in proc.stdout.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("["):
            in_pending = stripped == "[PENDING]"
            continue
        if in_pending:
            continue
        key, sep, value = line.partition(": ")
        if not sep:
            continue
        key = key.strip()
        value = value.strip()
        if key == "description":
            value = unquote(value)
        config[key] = value
    return config


def vm_is_template(config: dict[str, str]) -> bool:
    return config.get("template") == "1"


def vm_is_running(vmid: int) -> bool:
    return vm_status(vmid) == "running"


def disk_volumes(config: dict[str, str]) -> list[dict[str, str]]:
    disks: list[dict[str, str]] = []
    for key, value in config.items():
        if not (DISK_KEY_RE.match(key) or key in SPECIAL_DISK_KEYS):
            continue
        volume = value.split(",", 1)[0].strip()
        if not volume or volume == "none":
            continue
        disks.append({"key": key, "volume": volume})
    return disks


def volume_path(volume: str) -> str:
    proc = run(["pvesm", "path", volume])
    return proc.stdout.strip()


def disk_format(path: str) -> str:
    proc = run(["qemu-img", "info", "--output=json", path], check=False)
    if proc.returncode != 0:
        return "unknown"
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return "unknown"
    return str(data.get("format") or "unknown")


def virtual_size(path: str) -> int:
    """Guest-visible size of an image, which may be open by a running VM."""
    proc = run(["qemu-img", "info", "--output=json", "--force-share", path])
    try:
        size = int(json.loads(proc.stdout)["virtual-size"])
    except (ValueError, KeyError, TypeError) as exc:
        raise HostError(f"could not read the size of {path}") from exc
    if size <= 0:
        raise HostError(f"{path} has no size")
    return size


def disk_info(config: dict[str, str]) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for disk in disk_volumes(config):
        try:
            path = volume_path(disk["volume"])
            fmt = disk_format(path)
        except HostError:
            path = ""
            fmt = "unknown"
        out.append({**disk, "path": path, "format": fmt})
    return out


def nic_config(config: dict[str, str]) -> list[dict[str, Any]]:
    nics: list[dict[str, Any]] = []
    for key in sorted(config, key=lambda k: int(k[3:]) if k.startswith("net") and k[3:].isdigit() else 0):
        if not NIC_KEY_RE.match(key):
            continue
        raw = config[key]
        parts = [p.strip() for p in raw.split(",") if p.strip()]
        nic: dict[str, Any] = {"key": key, "model": "virtio", "mac": None, "bridge": None, "tag": None, "raw": raw}
        for part in parts:
            if "=" not in part:
                continue
            name, value = part.split("=", 1)
            if name in {"virtio", "e1000", "e1000e", "rtl8139", "vmxnet3"}:
                nic["model"] = name
                nic["mac"] = value
            elif name == "bridge":
                nic["bridge"] = value
            elif name == "tag":
                nic["tag"] = _int_or_zero(value)
        nics.append(nic)
    return nics


def guest_agent_enabled(config: dict[str, str]) -> bool:
    return config.get("agent") == "1"


def has_tpm(config: dict[str, str]) -> bool:
    return "tpmstate0" in config


def has_efi(config: dict[str, str]) -> bool:
    return "efidisk0" in config or config.get("bios") == "ovmf"


def guest_set_time(vmid: int) -> tuple[bool, str]:
    """Set the guest clock through the QEMU guest agent.

    Proxmox's `qm guest cmd` only exposes a fixed command list that does not
    include guest-set-time, so talk to the agent socket directly. The agent
    takes nanoseconds since the epoch.
    """
    from hotclone.qmp import QGAClient

    try:
        with QGAClient(vmid) as qga:
            qga.command("guest-set-time", time=time.time_ns())
        return True, "guest-set-time"
    except Exception as exc:  # noqa: BLE001 - best effort clock sync
        detail = str(exc)
        # Many Linux guests lack /sbin/hwclock; the agent sets the system
        # clock before trying to update the hardware clock, so this is benign.
        if "hardware clock" in detail:
            return True, "guest-set-time (hardware clock not updated)"
        return False, detail


def pool_exists(pool: str) -> bool:
    proc = run(
        ["pvesh", "get", f"/pools/{pool}", "--output-format", "json"],
        check=False,
    )
    return proc.returncode == 0


def pool_add(pool: str, vmid: int) -> None:
    run(["pvesh", "set", f"/pools/{pool}", "--vms", str(vmid)])


def pool_remove(pool: str, vmid: int) -> None:
    run(
        ["pvesh", "set", f"/pools/{pool}", "--vms", str(vmid), "--delete", "1"],
        check=False,
    )


def qm_clone(
    source_vmid: int,
    target_vmid: int,
    name: str,
    storage: str,
    pool: str | None = None,
) -> subprocess.CompletedProcess[str]:
    args = [
        "qm",
        "clone",
        str(source_vmid),
        str(target_vmid),
        "--name",
        name,
        "--full",
        "1",
        "--storage",
        storage,
    ]
    if pool:
        args.extend(["--pool", pool])
    return run(args)


def qm_set(target_vmid: int, **options: Any) -> subprocess.CompletedProcess[str]:
    args = ["qm", "set", str(target_vmid)]
    for key, value in options.items():
        if value is None:
            continue
        args.extend([f"--{key.replace('_', '-')}", str(value)])
    return run(args)


def qm_start(vmid: int) -> subprocess.CompletedProcess[str]:
    return run(["qm", "start", str(vmid)])


def qm_stop(vmid: int, force: bool = True) -> subprocess.CompletedProcess[str]:
    args = ["qm", "stop", str(vmid)]
    if force:
        args.append("--skiplock")
    return run(args, check=False)


def qm_destroy(vmid: int, purge: bool = True) -> subprocess.CompletedProcess[str]:
    args = ["qm", "destroy", str(vmid)]
    if purge:
        args.extend(["--purge", "1"])
    return run(args, check=False)


def _int_or_zero(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0
