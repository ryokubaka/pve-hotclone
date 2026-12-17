"""Live-clone orchestration.

The clone is built from two primitives:

* a QEMU live migration with ``pause-before-switchover``: RAM and device state
  are pre-copied while the source runs, then the source pauses for the final
  switchover;
* external qcow2 snapshots taken at that pause: the source's active disk
  (qcow2 or raw) is frozen and becomes the backing file for the clone, while
  the source continues on a new qcow2 overlay.

Both overlays are created before the migration starts, so the pause only opens
the source overlay and switches the block graph. Where an overlay file goes and
how its volume ID is written comes from the storage backend
(``hotclone.storage``).

A disk on a block storage (LVM) is frozen onto overlays in a scratch file
storage. After the clone, ``hotclone.normalize`` gives the target a native
volume and moves the source back onto its original one.

The target is started in incoming-migration mode, receives the source's state at
the pause, and is resumed together with the source. No guest boot happens.

All sources in a set are paused before any target resumes, so the disk freeze
for every source happens at one barrier.
"""

from __future__ import annotations

import os
import re
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from hotclone import lvm, normalize, pveconfig, proxmox, storage
from hotclone.clone import CloneResult, source_formats
from hotclone.errors import CloneError
from hotclone.plan import ClonePlan, CloneTarget
from hotclone.qmp import QMPClient

MIGRATE_SOCKET_DIR = Path("/run/qemu-server")
PRE_SWITCHOVER_TIMEOUT = 120.0
MIGRATION_TIMEOUT = 120.0
DISK_INDEX_RE = re.compile(r"-disk-(\d+)(?:\.[A-Za-z0-9]+)?$")
FORMAT_DRIVERS = {"qcow2", "raw"}


@dataclass
class PreparedDisk:
    key: str
    volume: str
    path: str
    format: str
    storage: str
    index: int
    target_volume: str
    target_overlay: Path
    source_overlay: Path
    source_overlay_volume: str
    overlay_node: str
    native: storage.NativeDisk | None = None
    node: str | None = None
    frozen: bool = False


@dataclass
class PreparedClone:
    target: CloneTarget
    source_config: dict[str, str]
    disks: list[PreparedDisk] = field(default_factory=list)
    target_storage: str = ""
    qmp: QMPClient | None = None
    started_at: float = 0.0
    pre_switchover_at: float | None = None
    frozen_at: float | None = None
    continued_at: float | None = None
    migrated_at: float | None = None
    resumed_at: float | None = None
    target_started: bool = False
    config_rewritten: bool = False

    @property
    def source_replacements(self) -> dict[str, str]:
        """Config replacements for the disks already frozen at the barrier."""
        return {disk.key: disk.source_overlay_volume for disk in self.disks if disk.frozen}

    def normalize_state(self, *, frozen_only: bool = False) -> normalize.State | None:
        """What normalization has to do for this clone, or ``None`` when nothing."""
        disks = [
            normalize.DiskState(
                key=disk.key,
                storage=disk.storage,
                origin_volume=disk.volume,
                origin_path=disk.path,
                source_overlay_volume=disk.source_overlay_volume,
                source_overlay_path=str(disk.source_overlay),
                target_overlay_volume=disk.target_volume,
                target_overlay_path=str(disk.target_overlay),
                target_volume=disk.native.volume,
                target_vg=disk.native.vg,
                target_lv=disk.native.lv,
            )
            for disk in self.disks
            if disk.native is not None and (disk.frozen or not frozen_only)
        ]
        if not disks:
            return None
        return normalize.State(
            source_vmid=self.target.source_vmid, target_vmid=self.target.target_vmid, disks=disks
        )


def clone_set(plan: ClonePlan) -> list[CloneResult]:
    """Clone every target in the plan from its running source.

    The plan must already be validated by ``clone.clone_instant``.
    """
    started_at = time.monotonic()
    prepared: list[PreparedClone] = []
    try:
        _prepare(plan, prepared)
        _start_targets(prepared)
        _start_migrations(prepared)
        _wait_for_pre_switchover(prepared)
        _freeze_sources(prepared)
        _continue_migrations(prepared)
        _rewrite_source_configs(prepared)
        _wait_for_completion(prepared)
        _resume(prepared)
    except Exception as exc:
        _rollback(prepared)
        _normalize_after_rollback(prepared)
        if isinstance(exc, CloneError):
            raise
        raise CloneError(str(exc)) from exc

    results: list[CloneResult] = []
    for prep in prepared:
        elapsed_ms = int(((prep.resumed_at or time.monotonic()) - started_at) * 1000)
        timings = _timings(prep)
        print(
            f"  {prep.target.source_vmid} -> {prep.target.target_vmid} "
            f"pause={timings.get('pause_ms')}ms "
            f"freeze={timings.get('freeze_ms')}ms "
            f"migrate={timings.get('migrate_ms')}ms "
            f"ready={elapsed_ms}ms"
        )
        results.append(
            CloneResult(
                target_vmid=prep.target.target_vmid,
                source_vmid=prep.target.source_vmid,
                name=prep.target.name,
                ok=True,
                elapsed_ms=elapsed_ms,
                timings=timings,
            )
        )

    _sync_clocks(plan)
    _normalize(prepared, results)
    return results


def _normalize(prepared: list[PreparedClone], results: list[CloneResult]) -> None:
    """Move LVM disks onto native volumes. A failure leaves both VMs working on overlays."""
    by_target = {result.target_vmid: result for result in results}
    for prep in prepared:
        state = prep.normalize_state()
        if state is None:
            continue
        started = time.monotonic()
        try:
            normalize.run(state)
        except normalize.NormalizeError as exc:
            print(f"warning: {exc}")
            by_target[prep.target.target_vmid].warnings.append(str(exc))
        result = by_target[prep.target.target_vmid]
        if result.timings is not None:
            result.timings["copy_ms"] = int((time.monotonic() - started) * 1000)


def _normalize_after_rollback(prepared: list[PreparedClone]) -> None:
    """Put a rolled-back source back on its LVM volumes; its target is gone."""
    for prep in prepared:
        state = prep.normalize_state(frozen_only=True)
        if state is None:
            continue
        try:
            normalize.run(state)
        except normalize.NormalizeError as exc:
            print(f"warning: {exc}")


def _prepare(plan: ClonePlan, prepared: list[PreparedClone]) -> None:
    """Prepare every target, appending partial progress to ``prepared``.

    The caller passes the list so a failure part-way through preparation still
    leaves the already-prepared targets visible to the rollback path.
    """
    for target in plan.targets:
        created_paths: list[Path] = []
        created_dirs: list[Path] = []
        pool_added = False
        try:
            source_config = pveconfig.read_config(target.source_vmid)
            target_storage = target.storage or plan.storage
            locations: dict[str, storage.OverlayLocation] = {}

            def location(name: str) -> storage.OverlayLocation:
                if name not in locations:
                    locations[name] = storage.overlay_location(name)
                return locations[name]

            target_backend, _ = storage.resolve(target_storage)
            target_location = location(target_storage) if target_backend.holds_overlay_files else None
            scratch: storage.OverlayLocation | None = None
            allocating: dict[str, int] = {}
            stamp = int(time.time())
            token = uuid.uuid4().hex[:8]
            disks: list[PreparedDisk] = []

            disk_number = 0
            for key in pveconfig.disk_keys(source_config):
                volume = pveconfig.disk_volume(source_config[key])
                if volume is None:
                    continue
                source_path = proxmox.volume_path(volume)
                fmt = proxmox.disk_format(source_path)
                allowed = source_formats(key)
                if fmt not in allowed:
                    raise CloneError(
                        f"source VM {target.source_vmid} disk {key} is {fmt}; "
                        f"the live clone needs {' or '.join(allowed)}"
                    )
                source_storage = _volume_storage(volume)
                index = _disk_index(source_path, disk_number)
                disk_number += 1

                source_backend, source_cfg = storage.resolve(source_storage)
                native: storage.NativeDisk | None = None
                if isinstance(source_backend, storage.LvmBackend):
                    if scratch is None:
                        scratch = storage.scratch_location(plan.scratch_storage, plan.storage)
                    native = source_backend.native_disk(
                        source_cfg, source_storage, target.target_vmid, index
                    )
                    if lvm.lv_info(native.vg, native.lv) is not None:
                        raise CloneError(f"LV {native.vg}/{native.lv} already exists")
                    if source_backend.allocates:
                        allocating[source_storage] = allocating.get(source_storage, 0) + (
                            proxmox.virtual_size(source_path)
                        )
                        problem = source_backend.space_problem(source_cfg, allocating[source_storage])
                        if problem:
                            raise CloneError(f"storage {source_storage!r}: {problem}")
                    if target_storage != source_storage:
                        print(
                            f"warning: target VM {target.target_vmid} disk {key} goes to "
                            f"{source_storage}: its LV stays in the source disk's volume group"
                        )
                    source_location = scratch
                    disk_location = scratch
                else:
                    source_location = location(source_storage)
                    disk_location = target_location or source_location
                    if target_location is None:
                        print(
                            f"warning: target VM {target.target_vmid} disk {key} goes to "
                            f"{source_storage}: {target_storage} cannot hold overlay files"
                        )

                filename = f"vm-{target.target_vmid}-disk-{index}.qcow2"
                dest_path = disk_location.overlay_path(target.target_vmid, filename)
                overlay_name = (
                    f"vm-{target.source_vmid}-disk-{index}.hotclone-{stamp}-{token}.qcow2"
                )
                overlay_path = source_location.overlay_path(target.source_vmid, overlay_name)
                created_dirs.extend(_create_overlay(source_path, fmt, dest_path))
                created_paths.append(dest_path)

                # The source overlay is created now so that the pause only has
                # to open it (blockdev-snapshot-sync mode=existing).
                created_dirs.extend(_create_overlay(source_path, fmt, overlay_path))
                created_paths.append(overlay_path)

                disks.append(
                    PreparedDisk(
                        key=key,
                        volume=volume,
                        path=source_path,
                        format=fmt,
                        storage=source_storage,
                        index=index,
                        target_volume=disk_location.volume_id(target.target_vmid, filename),
                        target_overlay=dest_path,
                        source_overlay=overlay_path,
                        source_overlay_volume=source_location.volume_id(
                            target.source_vmid, overlay_name
                        ),
                        overlay_node=f"hc-{token}-{index}",
                        native=native,
                    )
                )

            if not disks:
                raise CloneError(f"source VM {target.source_vmid} has no disks to clone")

            target_config = pveconfig.build_target_config(
                target.source_vmid,
                target,
                {disk.key: disk.target_volume for disk in disks},
            )
            pveconfig.write_config(target.target_vmid, target_config)
            if target.pool:
                proxmox.pool_add(target.pool, target.target_vmid)
                pool_added = True

            prepared.append(
                PreparedClone(
                    target=target,
                    source_config=source_config,
                    disks=disks,
                    target_storage=target_storage,
                    started_at=time.monotonic(),
                )
            )
        except Exception:
            if pool_added and target.pool:
                proxmox.pool_remove(target.pool, target.target_vmid)
            for path in created_paths:
                _unlink_quietly(path)
            for directory in reversed(created_dirs):
                try:
                    directory.rmdir()
                except OSError:
                    pass
            config_path = pveconfig.config_path(target.target_vmid)
            if config_path.exists():
                config_path.unlink()
            raise


def _start_targets(prepared: list[PreparedClone]) -> None:
    helper = _helper_path()
    for prep in prepared:
        vmid = prep.target.target_vmid
        proc = proxmox.run(["perl", str(helper), str(vmid)], timeout=120)
        if proc.stdout.strip():
            print(proc.stdout.strip())
        socket_path = MIGRATE_SOCKET_DIR / f"{vmid}.migrate"
        deadline = time.monotonic() + 30
        while not socket_path.exists():
            if time.monotonic() > deadline:
                raise CloneError(
                    f"target VM {vmid} did not open migration socket {socket_path}"
                )
            time.sleep(0.05)
        prep.target_started = True


def _start_migrations(prepared: list[PreparedClone]) -> None:
    for prep in prepared:
        qmp = QMPClient(prep.target.source_vmid)
        prep.qmp = qmp
        for disk in prep.disks:
            disk.node = _find_format_node(qmp, disk.path)
        qmp.command(
            "migrate-set-capabilities",
            capabilities=[{"capability": "pause-before-switchover", "state": True}],
        )
        qmp.command(
            "migrate-set-parameters",
            **{"downtime-limit": 300, "max-bandwidth": 0},
        )
        uri = f"unix:{MIGRATE_SOCKET_DIR}/{prep.target.target_vmid}.migrate"
        qmp.command("migrate", uri=uri)


def _wait_for_pre_switchover(prepared: list[PreparedClone]) -> None:
    deadline = time.monotonic() + PRE_SWITCHOVER_TIMEOUT
    while time.monotonic() < deadline:
        statuses = {prep.target.source_vmid: _migration_status(prep) for prep in prepared}
        for prep in prepared:
            if statuses[prep.target.source_vmid] == "pre-switchover" and prep.pre_switchover_at is None:
                prep.pre_switchover_at = time.monotonic()
        if all(status == "pre-switchover" for status in statuses.values()):
            return
        for vmid, status in statuses.items():
            if status in ("failed", "cancelled"):
                raise CloneError(f"source VM {vmid} migration ended with status {status}")
        time.sleep(0.05)
    raise CloneError("timed out waiting for every source to reach pre-switchover")


def _freeze_sources(prepared: list[PreparedClone]) -> None:
    """Move every source onto its pre-created overlay, freezing its disks.

    Each disk is marked frozen as soon as its snapshot succeeds, so a failure
    part-way through still rewrites the config of every disk already moved.
    """
    for prep in prepared:
        assert prep.qmp is not None
        for disk in prep.disks:
            snapshot_started = time.monotonic()
            prep.qmp.command(
                "blockdev-snapshot-sync",
                **{
                    "node-name": disk.node,
                    "snapshot-file": str(disk.source_overlay),
                    "snapshot-node-name": disk.overlay_node,
                    "format": "qcow2",
                    "mode": "existing",
                },
            )
            disk.frozen = True
            snapshot_ms = int((time.monotonic() - snapshot_started) * 1000)
            print(
                f"  freeze {prep.target.source_vmid} {disk.key}: snapshot={snapshot_ms}ms"
            )
        prep.frozen_at = time.monotonic()


def _rewrite_source_configs(prepared: list[PreparedClone]) -> None:
    """Point the source configs at their new overlays.

    This runs after migrate-continue, outside the guest's paused window. The
    source's active block node already changed at the freeze; the config must
    follow it before the source is resumed, otherwise a restart would fall
    back to the frozen backing file.
    """
    for prep in prepared:
        replacements = prep.source_replacements
        if not replacements or prep.config_rewritten:
            continue
        pveconfig.rewrite_disk_volumes(prep.target.source_vmid, replacements)
        prep.config_rewritten = True


def _continue_migrations(prepared: list[PreparedClone]) -> None:
    for prep in prepared:
        assert prep.qmp is not None
        prep.qmp.command("migrate-continue", state="pre-switchover")
        prep.continued_at = time.monotonic()


def _wait_for_completion(prepared: list[PreparedClone]) -> None:
    deadline = time.monotonic() + MIGRATION_TIMEOUT
    while time.monotonic() < deadline:
        statuses = {prep.target.source_vmid: _migration_status(prep) for prep in prepared}
        for prep in prepared:
            if statuses[prep.target.source_vmid] == "completed" and prep.migrated_at is None:
                prep.migrated_at = time.monotonic()
        if all(status == "completed" for status in statuses.values()):
            return
        for vmid, status in statuses.items():
            if status in ("failed", "cancelled"):
                raise CloneError(f"source VM {vmid} migration ended with status {status}")
        time.sleep(0.05)
    raise CloneError("timed out waiting for every migration to complete")


def _resume(prepared: list[PreparedClone]) -> None:
    for prep in prepared:
        assert prep.qmp is not None
        prep.qmp.command("cont")
        prep.qmp.close()
        prep.qmp = None

        with QMPClient(prep.target.target_vmid) as target_qmp:
            status = target_qmp.command("query-status").get("return", {}).get("status")
            if status != "running":
                target_qmp.command("cont")
        prep.resumed_at = time.monotonic()


def _sync_clocks(plan: ClonePlan) -> None:
    for target in plan.targets:
        ok, detail = proxmox.guest_set_time(target.target_vmid)
        if not ok:
            print(f"warning: clock sync failed for {target.target_vmid}: {detail}")


def _rollback(prepared: list[PreparedClone]) -> None:
    for prep in prepared:
        if prep.source_replacements and not prep.config_rewritten:
            try:
                _rewrite_source_configs([prep])
            except Exception as exc:  # noqa: BLE001 - best effort
                print(
                    f"warning: could not rewrite config for source "
                    f"{prep.target.source_vmid}: {exc}"
                )

        qmp = prep.qmp
        if qmp is not None:
            try:
                status = _migration_status(prep)
                if status in ("setup", "active", "pre-switchover"):
                    qmp.command("migrate_cancel")
            except Exception:  # noqa: BLE001 - best effort
                pass
            try:
                qmp.command("cont")
            except Exception:  # noqa: BLE001 - best effort
                pass
            qmp.close()
            prep.qmp = None

        for disk in prep.disks:
            if not disk.frozen:
                _unlink_quietly(disk.source_overlay)

    for prep in prepared:
        vmid = prep.target.target_vmid
        if not prep.target_started and not proxmox.vm_exists(vmid):
            continue
        try:
            if proxmox.vm_is_running(vmid):
                proxmox.qm_stop(vmid)
            proxmox.qm_destroy(vmid)
        except Exception as exc:  # noqa: BLE001 - best effort
            print(f"warning: rollback of target {vmid} failed: {exc}")


def _timings(prep: PreparedClone) -> dict[str, Any]:
    def delta(start: float | None, end: float | None) -> int | None:
        if start is None or end is None:
            return None
        return int((end - start) * 1000)

    return {
        "pause_ms": delta(prep.pre_switchover_at, prep.continued_at),
        "freeze_ms": delta(prep.pre_switchover_at, prep.frozen_at),
        "migrate_ms": delta(prep.started_at, prep.migrated_at),
        "ready_ms": delta(prep.started_at, prep.resumed_at),
        "copy_ms": 0,
    }


def _migration_status(prep: PreparedClone) -> str:
    assert prep.qmp is not None
    response = prep.qmp.command("query-migrate").get("return", {})
    return str(response.get("status") or "none")


def _find_format_node(qmp: QMPClient, path: str) -> str:
    """Find the qcow2 or raw format node that sits on ``path``."""
    nodes = qmp.command("query-named-block-nodes").get("return", [])
    candidates = [node for node in nodes if node.get("drv") in FORMAT_DRIVERS]
    for node in candidates:
        if node.get("file") == path and node.get("node-name"):
            return str(node["node-name"])
    for node in candidates:
        if os.path.basename(path) in str(node.get("file", "")) and node.get("node-name"):
            return str(node["node-name"])
    raise CloneError(f"could not find the block node for {path}")


def _helper_path() -> Path:
    path = storage.incoming_helper_path()
    if path is None:
        raise CloneError(
            "the incoming-migration helper is not installed; run install.sh "
            f"(expected {storage.INSTALLED_HELPER})"
        )
    return path


def _volume_storage(volume: str) -> str:
    storage, sep, _ = volume.partition(":")
    if not sep:
        raise CloneError(f"volume {volume!r} has no storage prefix")
    return storage


def _disk_index(path: str, fallback: int) -> int:
    match = DISK_INDEX_RE.search(os.path.basename(path))
    if match:
        return int(match.group(1))
    return fallback


def _create_overlay(backing_path: str, backing_format: str, dest_path: Path) -> list[Path]:
    """Create a qcow2 overlay; return the directories created for it, outermost first."""
    created = [parent for parent in reversed(dest_path.parents) if not parent.exists()]
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    if dest_path.exists():
        dest_path.unlink()
    proxmox.run(
        [
            "qemu-img",
            "create",
            "-f",
            "qcow2",
            "-b",
            backing_path,
            "-F",
            backing_format,
            str(dest_path),
        ]
    )
    return created


def _unlink_quietly(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass
