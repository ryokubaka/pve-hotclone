"""Move cloned VMs from temporary overlays onto native block volumes.

A disk on a block storage (LVM-thin) cannot hold the qcow2 overlays the live
clone freezes onto, so the freeze puts both overlays on a scratch file storage,
backed by the frozen source volume. After the clone, while both VMs run:

1. Target: create its native volume from the frozen source volume (an LVM thin
   snapshot), copy the target overlay's own writes onto it with
   ``blockdev-mirror`` (``sync`` from the backend), and pivot. Then point the
   target config at the native volume and delete the overlay.
2. Source, only after its target is off the frozen volume: commit the source
   overlay back into the original volume (active ``block-commit``) and restore
   the original config entry.

The end state has no backing chains: the source config is unchanged and the
target has its own native volume.

Each step checks the VM config and QEMU's block graph first, so a run that was
interrupted can be repeated with ``hotclone normalize``. A stopped VM is
normalized offline with ``qemu-img``. The state is kept in ``STATE_DIR`` until
both sides are done.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from hotclone import lvm, proxmox, pveconfig, storage
from hotclone.errors import HotcloneError
from hotclone.qmp import QMPClient

STATE_DIR = Path("/var/lib/hotclone/normalize")
JOB_TIMEOUT = 600.0
JOB_POLL_INTERVAL = 0.2


class NormalizeError(HotcloneError):
    """A VM could not be moved onto its native volume. It keeps running on its overlay."""

    exit_code = 7


@dataclass
class DiskState:
    key: str
    storage: str
    origin_volume: str
    origin_path: str
    source_overlay_volume: str
    source_overlay_path: str
    target_overlay_volume: str
    target_overlay_path: str
    target_volume: str
    target_vg: str
    target_lv: str

    @property
    def target_path(self) -> str:
        return f"/dev/{self.target_vg}/{self.target_lv}"


@dataclass
class State:
    source_vmid: int
    target_vmid: int
    disks: list[DiskState] = field(default_factory=list)

    @property
    def path(self) -> Path:
        return state_path(self.target_vmid)

    def save(self) -> None:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(f".{self.path.name}.tmp")
        tmp.write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")
        os.replace(tmp, self.path)

    def remove(self) -> None:
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "State":
        return cls(
            source_vmid=int(data["source_vmid"]),
            target_vmid=int(data["target_vmid"]),
            disks=[DiskState(**disk) for disk in data["disks"]],
        )


def state_path(target_vmid: int) -> Path:
    return STATE_DIR / f"{target_vmid}.json"


def load(target_vmid: int) -> State:
    path = state_path(target_vmid)
    try:
        return State.from_dict(json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        raise NormalizeError(f"VM {target_vmid} has no pending normalization") from None
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise NormalizeError(f"cannot read {path}: {exc}") from exc


def pending_targets() -> list[int]:
    if not STATE_DIR.is_dir():
        return []
    out: list[int] = []
    for path in STATE_DIR.glob("*.json"):
        if path.stem.isdigit():
            out.append(int(path.stem))
    return sorted(out)


def run(state: State, report: Callable[[str], None] = print) -> None:
    """Normalize every disk of one clone. Raises NormalizeError and keeps the state on failure."""
    state.save()
    started = time.monotonic()
    try:
        for disk in state.disks:
            _normalize_target(state, disk, report)
        for disk in state.disks:
            _normalize_source(state, disk, report)
    except Exception as exc:
        raise NormalizeError(
            f"normalization of {state.source_vmid} -> {state.target_vmid} stopped: {exc}; "
            f"both VMs keep running on their overlays; retry with "
            f"'hotclone normalize --vmid {state.target_vmid}'"
        ) from exc
    state.remove()
    report(
        f"  normalize {state.source_vmid} -> {state.target_vmid}: "
        f"{len(state.disks)} disk(s) in {int((time.monotonic() - started) * 1000)}ms"
    )


def _normalize_target(state: State, disk: DiskState, report: Callable[[str], None]) -> None:
    vmid = state.target_vmid
    if not proxmox.vm_exists(vmid):
        # The clone was rolled back. A native LV that no config owns is ours.
        if lvm.lv_info(disk.target_vg, disk.target_lv) is not None:
            lvm.remove(disk.target_vg, disk.target_lv)
        return

    config = pveconfig.read_config(vmid)
    entry = config.get(disk.key, "")
    current = pveconfig.disk_volume(entry)
    if current == disk.target_volume:
        _unlink_quietly(Path(disk.target_overlay_path))
        return
    if current != disk.target_overlay_volume:
        raise NormalizeError(
            f"target VM {vmid} disk {disk.key} is {current}; expected {disk.target_overlay_volume}"
        )

    backend, cfg = storage.resolve(disk.storage)
    if not isinstance(backend, storage.LvmThinBackend):
        raise NormalizeError(f"storage {disk.storage!r} does not normalize")
    native = storage.NativeDisk(
        storage=disk.storage, volume=disk.target_volume, vg=disk.target_vg, lv=disk.target_lv
    )
    if lvm.lv_info(native.vg, native.lv) is None:
        backend.provision(native, disk.origin_volume)

    step_started = time.monotonic()
    if proxmox.vm_is_running(vmid):
        with QMPClient(vmid) as qmp:
            _mirror_onto(qmp, disk.key, disk.target_overlay_path, native.path, backend.mirror_sync, entry)
    else:
        lvm.activate(native.vg, native.lv)
        _commit_offline_onto(disk.target_overlay_path, native.path)
    pveconfig.rewrite_disk_volumes(vmid, {disk.key: disk.target_volume})
    _unlink_quietly(Path(disk.target_overlay_path))
    report(
        f"  normalize {vmid} {disk.key}: {disk.target_volume} "
        f"in {int((time.monotonic() - step_started) * 1000)}ms"
    )


def _normalize_source(state: State, disk: DiskState, report: Callable[[str], None]) -> None:
    vmid = state.source_vmid
    config = pveconfig.read_config(vmid)
    current = pveconfig.disk_volume(config.get(disk.key, ""))
    if current == disk.origin_volume:
        _unlink_quietly(Path(disk.source_overlay_path))
        return
    if current != disk.source_overlay_volume:
        raise NormalizeError(
            f"source VM {vmid} disk {disk.key} is {current}; expected {disk.source_overlay_volume}"
        )

    step_started = time.monotonic()
    if proxmox.vm_is_running(vmid):
        with QMPClient(vmid) as qmp:
            _commit_active(qmp, disk.key, disk.source_overlay_path, disk.origin_path)
    else:
        backend, cfg = storage.resolve(disk.storage)
        if not isinstance(backend, storage.LvmThinBackend):
            raise NormalizeError(f"storage {disk.storage!r} does not normalize")
        lvm.activate(str(cfg["vgname"]), backend.lv_name(disk.origin_volume))
        proxmox.run(["qemu-img", "commit", "-f", "qcow2", disk.source_overlay_path], timeout=None)
    pveconfig.rewrite_disk_volumes(vmid, {disk.key: disk.origin_volume})
    _unlink_quietly(Path(disk.source_overlay_path))
    report(
        f"  normalize {vmid} {disk.key}: back on {disk.origin_volume} "
        f"in {int((time.monotonic() - step_started) * 1000)}ms"
    )


def _mirror_onto(
    qmp: QMPClient, key: str, overlay_path: str, native_path: str, sync: str, entry: str
) -> None:
    """Copy the running overlay onto ``native_path`` and pivot the device to it."""
    nodes = _named_nodes(qmp)
    overlay = _node_on(nodes, overlay_path)
    if overlay is None:
        if _node_on(nodes, native_path) is not None:
            return
        raise NormalizeError(f"VM {qmp.vmid} has no block node on {overlay_path} or {native_path}")

    target_node = f"hcn-{key}"
    if not any(node.get("node-name") == target_node for node in nodes):
        qmp.command("blockdev-add", **_raw_node_options(target_node, native_path, overlay, entry))

    root = _root_node(qmp, key)
    overlay_name = str(overlay["node-name"])
    args: dict[str, Any] = {
        "job-id": f"hc-mirror-{key}",
        "device": root,
        "target": target_node,
        "sync": sync,
        "copy-mode": "write-blocking",
        "auto-dismiss": False,
    }
    if root != overlay_name:
        args["replaces"] = overlay_name
    try:
        _run_job(qmp, "blockdev-mirror", args)
    except Exception:
        _blockdev_del_quietly(qmp, target_node)
        raise
    # Proxmox adds the overlay with -blockdev, so QEMU keeps it, and its open
    # backing file, after the pivot. Drop it so the source can write the
    # frozen volume again.
    _blockdev_del_quietly(qmp, overlay_name)


def _commit_active(qmp: QMPClient, key: str, overlay_path: str, origin_path: str) -> None:
    nodes = _named_nodes(qmp)
    overlay = _node_on(nodes, overlay_path)
    base = _node_on(nodes, origin_path)
    if base is None:
        raise NormalizeError(f"VM {qmp.vmid} has no block node on {origin_path}")
    if overlay is None:
        return
    _run_job(
        qmp,
        "block-commit",
        {
            "job-id": f"hc-commit-{key}",
            "device": _root_node(qmp, key),
            "top-node": str(overlay["node-name"]),
            "base-node": str(base["node-name"]),
            "auto-dismiss": False,
        },
    )
    _blockdev_del_quietly(qmp, str(overlay["node-name"]))


def _commit_offline_onto(overlay_path: str, native_path: str) -> None:
    proxmox.run(
        ["qemu-img", "rebase", "-u", "-f", "qcow2", "-b", native_path, "-F", "raw", overlay_path]
    )
    proxmox.run(["qemu-img", "commit", "-f", "qcow2", overlay_path], timeout=None)


def _run_job(qmp: QMPClient, command: str, args: dict[str, Any], timeout: float | None = None) -> None:
    """Start a block job (or adopt one left by an interrupted run) and wait for it."""
    job_id = str(args["job-id"])
    if _find_job(qmp, job_id) is None:
        qmp.command(command, **args)
    deadline = time.monotonic() + (JOB_TIMEOUT if timeout is None else timeout)
    completed = False
    while True:
        job = _find_job(qmp, job_id)
        if job is None:
            raise NormalizeError(f"{command} job {job_id} disappeared on VM {qmp.vmid}")
        status = job.get("status")
        if status == "ready" and not completed:
            qmp.command("job-complete", id=job_id)
            completed = True
        elif status == "concluded":
            error = job.get("error")
            qmp.command("job-dismiss", id=job_id)
            if error:
                raise NormalizeError(f"{command} job {job_id} failed on VM {qmp.vmid}: {error}")
            return
        if time.monotonic() > deadline:
            try:
                qmp.command("job-cancel", id=job_id)
            except Exception:  # noqa: BLE001 - best effort
                pass
            raise NormalizeError(f"{command} job {job_id} timed out on VM {qmp.vmid}")
        time.sleep(JOB_POLL_INTERVAL)


def _find_job(qmp: QMPClient, job_id: str) -> dict[str, Any] | None:
    for job in qmp.command("query-jobs").get("return", []):
        if job.get("id") == job_id:
            return job
    return None


def _named_nodes(qmp: QMPClient) -> list[dict[str, Any]]:
    return list(qmp.command("query-named-block-nodes").get("return", []))


def _node_on(nodes: list[dict[str, Any]], path: str) -> dict[str, Any] | None:
    for node in nodes:
        if node.get("drv") in {"qcow2", "raw"} and node.get("file") == path and node.get("node-name"):
            return node
    return None


def _root_node(qmp: QMPClient, key: str) -> str:
    """The root node of a disk: Proxmox's throttle node, or the -drive device's root."""
    drive = f"drive-{key}"
    for entry in qmp.command("query-block").get("return", []):
        inserted = entry.get("inserted") or {}
        node = inserted.get("node-name")
        if entry.get("device") == drive or node == drive:
            return str(node or drive)
    raise NormalizeError(f"VM {qmp.vmid} has no block device {drive}")


def _raw_node_options(
    node_name: str, path: str, like: dict[str, Any], entry: str
) -> dict[str, Any]:
    """A raw node on a block device with the cache and discard settings of ``like``."""
    cache = like.get("cache") or {}
    discard = any(part.strip() == "discard=on" for part in entry.split(",")[1:])
    detect_zeroes = str(like.get("detect_zeroes") or "off")
    if detect_zeroes == "unmap" and not discard:
        detect_zeroes = "on"
    return {
        "driver": "raw",
        "node-name": node_name,
        "discard": "unmap" if discard else "ignore",
        "detect-zeroes": detect_zeroes,
        "cache": {"direct": bool(cache.get("direct")), "no-flush": bool(cache.get("no-flush"))},
        "file": {"driver": "host_device", "filename": path},
    }


def _blockdev_del_quietly(qmp: QMPClient, node_name: str) -> None:
    try:
        qmp.command("blockdev-del", **{"node-name": node_name})
    except Exception:  # noqa: BLE001 - implicitly created nodes are freed by QEMU
        pass


def _unlink_quietly(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass
