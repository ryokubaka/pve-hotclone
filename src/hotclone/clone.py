"""Clone orchestration and host checks."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

from hotclone import __version__, locks, normalize, proxmox, storage
from hotclone.errors import CleanupError, CloneError, HostError, ValidationError
from hotclone.plan import ClonePlan, NetOverride

SOURCE_FORMATS = ("qcow2", "raw")


def source_formats(disk_key: str) -> tuple[str, ...]:
    """Formats the live clone accepts for a source disk.

    EFI and TPM state disks are not attached as ordinary QEMU block devices
    (pflash, swtpm), so a raw one cannot be frozen with a block-layer snapshot.
    """
    if disk_key in proxmox.SPECIAL_DISK_KEYS:
        return ("qcow2",)
    return SOURCE_FORMATS


@dataclass
class CloneResult:
    target_vmid: int
    source_vmid: int
    name: str
    ok: bool
    elapsed_ms: int
    error: str | None = None
    timings: dict[str, Any] | None = None
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "target_vmid": self.target_vmid,
            "source_vmid": self.source_vmid,
            "name": self.name,
            "ok": self.ok,
            "elapsed_ms": self.elapsed_ms,
            "error": self.error,
            "timings": self.timings,
            "warnings": self.warnings,
        }


@dataclass
class HostCheck:
    ok: bool
    node: str
    proxmox_version: str
    qemu_version: str
    instant_available: bool
    storage: list[dict[str, Any]] = field(default_factory=list)
    vms: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "node": self.node,
            "proxmox_version": self.proxmox_version,
            "qemu_version": self.qemu_version,
            "instant_available": self.instant_available,
            "storage": self.storage,
            "vms": self.vms,
            "warnings": self.warnings,
        }


def check_host() -> HostCheck:
    node = proxmox.node_name()
    pve = proxmox.pveversion()
    qemu = proxmox.qemu_version()
    warnings: list[str] = []

    pve_major = _major_version(pve, "pve-manager/")
    qemu_major = _major_version(qemu, "QEMU emulator version ")
    if pve_major != 9:
        warnings.append(f"Proxmox {pve} is not 9.x; hotclone {__version__} targets 9.x")
    if qemu_major != 11:
        warnings.append(f"{qemu} is not QEMU 11.x; hotclone {__version__} targets 11.x")

    storage_rows = [info.to_dict() for info in storage.all_storage()]
    for row in storage_rows:
        if not row["supported"] and "images" in row["content"].split(","):
            warnings.append(
                f"storage {row['name']} ({row['type']}) cannot be used for a live clone: {row['reason']}"
            )

    for target_vmid in normalize.pending_targets():
        warnings.append(
            f"VM {target_vmid} is still on temporary overlays; run 'hotclone normalize --vmid {target_vmid}'"
        )

    return HostCheck(
        ok=pve_major == 9 and qemu_major == 11,
        node=node,
        proxmox_version=pve,
        qemu_version=qemu,
        instant_available=storage.instant_available(),
        storage=storage_rows,
        vms=proxmox.list_vms(),
        warnings=warnings,
    )


def validate_plan_for_host(plan: ClonePlan, check: HostCheck) -> list[str]:
    plan.validate()
    if plan.node != check.node:
        raise HostError(f"plan node {plan.node!r} does not match host node {check.node!r}")

    cluster_nodes = {
        int(vm.get("vmid") or 0): str(vm.get("node") or "")
        for vm in proxmox.cluster_vms()
        if vm.get("vmid")
    }

    warnings: list[str] = []
    source_storages: set[str] = set()
    for target in plan.targets:
        if target.pool and not proxmox.pool_exists(target.pool):
            raise HostError(f"pool {target.pool!r} does not exist")
        if proxmox.vm_status(target.target_vmid) != "missing":
            raise ValidationError(
                f"target VMID {target.target_vmid} already exists; destroy it or pick another"
            )
        if proxmox.vm_status(target.source_vmid) != "running":
            raise HostError(f"source VM {target.source_vmid} is not running")
        config = proxmox.vm_config(target.source_vmid)
        if proxmox.vm_is_template(config):
            raise HostError(f"source VM {target.source_vmid} is a template, not a running VM")
        source_node = cluster_nodes.get(target.source_vmid)
        if source_node and source_node != plan.node:
            raise HostError(
                f"source VM {target.source_vmid} is on node {source_node}, plan node is {plan.node}"
            )
        for disk in proxmox.disk_info(config):
            fmt = disk.get("format", "unknown")
            allowed = source_formats(disk["key"])
            if fmt not in {*allowed, "unknown"}:
                raise HostError(
                    f"source VM {target.source_vmid} disk {disk['key']} is {fmt}; "
                    f"the live clone needs {' or '.join(allowed)}"
                )
            if fmt == "unknown":
                warnings.append(
                    f"source VM {target.source_vmid} disk {disk['key']} format could not be read"
                )
            storage_name, sep, _ = disk["volume"].partition(":")
            if sep:
                source_storages.add(storage_name)

    instant = plan.mode == "instant"
    warnings += storage.validate_plan_storage(
        plan,
        require_instant=instant,
        source_storages=source_storages if instant else None,
    )
    return warnings


@dataclass
class LockOptions:
    """Who is asking, for the job queue, and how long to wait for other jobs.

    ``timeout`` of ``None`` waits until the conflicting jobs finish.
    """

    owner: str | None = None
    task: str | None = None
    timeout: float | None = None


def _plan_lock(plan: ClonePlan, kind: str, lock: LockOptions | None):
    opts = lock or LockOptions()
    return locks.job_lock(
        kind,
        sources=[target.source_vmid for target in plan.targets],
        targets=[target.target_vmid for target in plan.targets],
        owner=opts.owner,
        task=opts.task,
        timeout=opts.timeout,
    )


def _validated(plan: ClonePlan) -> None:
    check = check_host()
    warnings = validate_plan_for_host(plan, check)
    for warning in warnings:
        print(f"warning: {warning}")


def clone_baseline(
    plan: ClonePlan, dry_run: bool = False, lock: LockOptions | None = None
) -> list[CloneResult]:
    """Clone with `qm clone` and start. This is the orchestration baseline.

    The host checks run inside the job lock, so another hotclone job cannot
    create a target VMID or use a source between the check and the clone.
    """
    if dry_run:
        _validated(plan)
        return _dry_run_results(plan)
    with _plan_lock(plan, "clone-baseline", lock):
        _validated(plan)
        return _clone_baseline_locked(plan)


def _clone_baseline_locked(plan: ClonePlan) -> list[CloneResult]:
    results: list[CloneResult] = []
    created: list[int] = []

    try:
        for target in plan.targets:
            started = time.monotonic()
            target_storage = target.storage or plan.storage
            proxmox.qm_clone(
                target.source_vmid,
                target.target_vmid,
                target.name,
                target_storage,
                target.pool,
            )
            created.append(target.target_vmid)

            options: dict[str, Any] = {}
            if target.description:
                options["description"] = target.description
            if target.onboot is not None:
                options["onboot"] = target.onboot
            for index, nic in enumerate(target.net):
                options[f"net{index}"] = _net_value(nic)
            if options:
                proxmox.qm_set(target.target_vmid, **options)

            proxmox.qm_start(target.target_vmid)

            source_config = proxmox.vm_config(target.source_vmid)
            if proxmox.guest_agent_enabled(source_config):
                ok, detail = proxmox.guest_set_time(target.target_vmid)
                if not ok:
                    print(f"warning: clock sync failed for {target.target_vmid}: {detail}")

            elapsed_ms = int((time.monotonic() - started) * 1000)
            results.append(
                CloneResult(
                    target_vmid=target.target_vmid,
                    source_vmid=target.source_vmid,
                    name=target.name,
                    ok=True,
                    elapsed_ms=elapsed_ms,
                )
            )
    except Exception as exc:
        for vmid in reversed(created):
            try:
                if proxmox.vm_is_running(vmid):
                    proxmox.qm_stop(vmid)
                proxmox.qm_destroy(vmid)
            except Exception as cleanup_exc:  # noqa: BLE001 - best effort
                print(f"warning: cleanup of {vmid} failed: {cleanup_exc}")
        raise CloneError(str(exc)) from exc

    return results


def clone_instant(
    plan: ClonePlan, dry_run: bool = False, lock: LockOptions | None = None
) -> list[CloneResult]:
    """Clone from the running source without a guest boot.

    Uses QEMU live migration with pause-before-switchover plus external qcow2
    snapshots taken at the pause. See hotclone.qemu_instant.

    The job lock covers the host checks and the whole clone: each source has
    one QMP connection and one migration at a time, and its config is rewritten
    at the freeze.
    """
    if dry_run:
        _validated(plan)
        return _dry_run_results(plan)

    try:
        # Imported here: hotclone.qemu_instant imports this module.
        from hotclone.qemu_instant import clone_set
    except ImportError as exc:
        raise CloneError(
            "instant mode is not available in this build; use --mode baseline"
        ) from exc

    with _plan_lock(plan, "clone-instant", lock):
        _validated(plan)
        return clone_set(plan)


def _dry_run_results(plan: ClonePlan) -> list[CloneResult]:
    return [
        CloneResult(
            target_vmid=target.target_vmid,
            source_vmid=target.source_vmid,
            name=target.name,
            ok=True,
            elapsed_ms=0,
        )
        for target in plan.targets
    ]


def cleanup(
    vmids: list[int], force: bool = False, lock: LockOptions | None = None
) -> list[dict[str, Any]]:
    """Stop and destroy VMIDs, waiting for any job still cloning them."""
    opts = lock or LockOptions()
    with locks.job_lock(
        "cleanup", targets=vmids, owner=opts.owner, task=opts.task, timeout=opts.timeout
    ):
        return _cleanup_locked(vmids, force)


def normalize_pending(
    vmids: list[int] | None = None, lock: LockOptions | None = None
) -> list[dict[str, Any]]:
    """Finish normalizations a clone left unfinished (all of them when ``vmids`` is None)."""
    opts = lock or LockOptions()
    rows: list[dict[str, Any]] = []
    for target_vmid in normalize.pending_targets() if vmids is None else vmids:
        state = normalize.load(target_vmid)
        with locks.job_lock(
            "normalize",
            sources=[state.source_vmid],
            targets=[target_vmid],
            owner=opts.owner,
            task=opts.task,
            timeout=opts.timeout,
        ):
            row: dict[str, Any] = {"vmid": target_vmid, "source_vmid": state.source_vmid}
            if not normalize.state_path(target_vmid).exists():
                rows.append({**row, "status": "done"})
                continue
            try:
                normalize.run(normalize.load(target_vmid))
            except normalize.NormalizeError as exc:
                rows.append({**row, "status": "failed", "error": str(exc)})
                continue
            rows.append({**row, "status": "done"})
    return rows


def _cleanup_locked(vmids: list[int], force: bool) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    errors: list[str] = []
    for vmid in vmids:
        if not proxmox.vm_exists(vmid):
            results.append({"vmid": vmid, "status": "missing"})
            continue
        try:
            if proxmox.vm_is_running(vmid):
                proc = proxmox.qm_stop(vmid)
                if proc.returncode != 0:
                    errors.append(f"stop {vmid}: {(proc.stderr or proc.stdout).strip()}")
            proc = proxmox.qm_destroy(vmid)
            if proc.returncode != 0:
                errors.append(f"destroy {vmid}: {(proc.stderr or proc.stdout).strip()}")
                results.append({"vmid": vmid, "status": "error"})
            else:
                results.append({"vmid": vmid, "status": "destroyed"})
        except Exception as exc:  # noqa: BLE001 - collect and report
            errors.append(f"{vmid}: {exc}")
            results.append({"vmid": vmid, "status": "error"})

    if errors and not force:
        raise CleanupError("; ".join(errors))
    return results


def _net_value(nic: NetOverride) -> str:
    parts: list[str] = []
    if nic.mac:
        parts.append(f"{nic.model}={nic.mac}")
    else:
        parts.append(nic.model)
    parts.append(f"bridge={nic.bridge}")
    if nic.tag is not None:
        parts.append(f"tag={nic.tag}")
    return ",".join(parts)


def _major_version(text: str, prefix: str) -> int | None:
    if prefix not in text:
        return None
    tail = text.split(prefix, 1)[1]
    head = tail.split("/", 1)[0].split(" ", 1)[0]
    try:
        return int(head.split(".", 1)[0])
    except (ValueError, IndexError):
        return None
