"""Command-line interface for pve-hotclone."""

from __future__ import annotations

import argparse
import json
import sys
import time

from hotclone import __version__, clone, locks, plan as plan_mod, proxmox
from hotclone.errors import HotcloneError, ValidationError


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "version":
            print(f"pve-hotclone {__version__}")
            return 0
        if args.command == "check":
            return _cmd_check(args)
        if args.command == "plan":
            return _cmd_plan(args)
        if args.command == "clone":
            return _cmd_clone(args)
        if args.command == "cleanup":
            return _cmd_cleanup(args)
        if args.command == "queue":
            return _cmd_queue(args)
        if args.command == "normalize":
            return _cmd_normalize(args)
        parser.print_help()
        return 2
    except HotcloneError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return exc.exit_code
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="hotclone",
        description="Live clone of running Proxmox VMs.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("version", help="print the plugin version")

    check = sub.add_parser("check", help="check the Proxmox host")
    check.add_argument("--json", action="store_true", help="print JSON")

    plan = sub.add_parser("plan", help="build a clone plan from source VMIDs")
    plan.add_argument("--source", required=True, help="comma-separated source VMIDs")
    plan.add_argument("--target", required=True, help="comma-separated target VMIDs")
    plan.add_argument("--out", default="plan.json", help="plan output path (default: plan.json)")
    plan.add_argument("--mode", choices=sorted(plan_mod.ALLOWED_MODES), default="instant")
    plan.add_argument("--storage", help="target storage (default: source disk storage)")
    plan.add_argument(
        "--scratch-storage",
        help="file storage for temporary overlays when a disk is on LVM (default: the plan storage if it holds files, else local)",
    )
    plan.add_argument("--node", help="Proxmox node (default: local hostname)")
    plan.add_argument("--name-prefix", default="", help="prefix for target names")
    plan.add_argument("--name-suffix", default="", help="suffix for target names")
    plan.add_argument("--bridge", help="override every target NIC bridge")
    plan.add_argument("--tag", type=int, help="override every target NIC VLAN tag")
    plan.add_argument("--description", help="override every target description")
    plan.add_argument("--pool", help="Proxmox pool for every target")
    plan.add_argument("--keep-macs", action="store_true", help="copy source MACs instead of generating new ones")
    plan.add_argument("--json", action="store_true", help="print the plan JSON instead of the path")

    clone_cmd = sub.add_parser("clone", help="clone a set from a plan")
    clone_cmd.add_argument("--plan", required=True, help="plan JSON path")
    clone_cmd.add_argument("--mode", choices=sorted(plan_mod.ALLOWED_MODES), help="override plan mode")
    clone_cmd.add_argument("--dry-run", action="store_true", help="validate and print only")
    clone_cmd.add_argument("--json", action="store_true", help="print JSON results")
    _add_job_args(clone_cmd)

    cleanup = sub.add_parser("cleanup", help="stop and destroy target VMIDs")
    cleanup.add_argument("--vmid", required=True, help="comma-separated VMIDs")
    cleanup.add_argument("--force", action="store_true", help="continue after errors")
    cleanup.add_argument("--json", action="store_true", help="print JSON results")
    _add_job_args(cleanup)

    queue = sub.add_parser("queue", help="list running and waiting hotclone jobs")
    queue.add_argument("--json", action="store_true", help="print JSON")

    normalize = sub.add_parser(
        "normalize", help="move clones left on temporary overlays onto their LVM volumes"
    )
    normalize.add_argument("--vmid", help="comma-separated target VMIDs (default: every pending one)")
    normalize.add_argument("--json", action="store_true", help="print JSON results")
    _add_job_args(normalize)

    return parser


def _add_job_args(cmd: argparse.ArgumentParser) -> None:
    cmd.add_argument("--owner", help="who started the job, shown in the queue (default: $SUDO_USER or $USER)")
    cmd.add_argument("--task", help="Proxmox task UPID, shown in the queue")
    cmd.add_argument(
        "--lock-timeout",
        type=float,
        help="give up after waiting this many seconds for other jobs (default: wait until they finish)",
    )


def _lock_options(args: argparse.Namespace) -> clone.LockOptions:
    timeout = args.lock_timeout
    if timeout is not None and timeout <= 0:
        raise ValidationError("--lock-timeout must be positive")
    return clone.LockOptions(owner=args.owner, task=args.task, timeout=timeout)


def _cmd_check(args: argparse.Namespace) -> int:
    check = clone.check_host()
    if args.json:
        print(json.dumps(check.to_dict(), indent=2))
    else:
        print(f"node: {check.node}")
        print(f"proxmox: {check.proxmox_version}")
        print(f"qemu: {check.qemu_version}")
        print(f"instant clone available: {'yes' if check.instant_available else 'no'}")
        print("storage:")
        for row in check.storage:
            supported = "supported" if row["supported"] else f"unsupported: {row['reason']}"
            print(
                f"  {row['name']}: {row['type']} ({supported}, "
                f"snapshots={'yes' if row['snapshot_capable'] else 'no'})"
            )
        print(f"vms: {len(check.vms)}")
        for warning in check.warnings:
            print(f"warning: {warning}")
    return 0 if check.ok else 3


def _cmd_plan(args: argparse.Namespace) -> int:
    source_vmids = _parse_vmids(args.source, "source")
    target_vmids = _parse_vmids(args.target, "target")
    node = args.node or proxmox.node_name()
    storage_name = args.storage or _source_storage(source_vmids[0])
    if not storage_name:
        raise ValidationError("could not detect target storage; pass --storage")

    plan = plan_mod.build_plan(
        source_vmids,
        target_vmids,
        node=node,
        storage=storage_name,
        mode=args.mode,
        name_prefix=args.name_prefix,
        name_suffix=args.name_suffix,
        bridge=args.bridge,
        tag=args.tag,
        description=args.description,
        pool=args.pool,
        keep_macs=args.keep_macs,
        scratch_storage=args.scratch_storage,
    )
    plan.save(args.out)
    if args.json:
        print(json.dumps(plan.to_dict(), indent=2))
    else:
        print(f"wrote {args.out}")
        for target in plan.targets:
            print(
                f"  {target.source_vmid} -> {target.target_vmid} "
                f"({target.name}, {len(target.net)} NIC override(s))"
            )
    return 0


def _cmd_clone(args: argparse.Namespace) -> int:
    plan = plan_mod.ClonePlan.load(args.plan)
    if args.mode:
        plan.mode = args.mode
        plan.validate()

    lock = _lock_options(args)
    if plan.mode == "baseline":
        results = clone.clone_baseline(plan, dry_run=args.dry_run, lock=lock)
    else:
        results = clone.clone_instant(plan, dry_run=args.dry_run, lock=lock)

    payload = [result.to_dict() for result in results]
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        for result in results:
            state = "ok" if result.ok else "failed"
            print(
                f"  {result.source_vmid} -> {result.target_vmid} "
                f"({result.name}): {state} in {result.elapsed_ms} ms"
            )
            if result.error:
                print(f"    {result.error}")
    return 0


def _cmd_cleanup(args: argparse.Namespace) -> int:
    vmids = _parse_vmids(args.vmid, "vmid")
    results = clone.cleanup(vmids, force=args.force, lock=_lock_options(args))
    if args.json:
        print(json.dumps(results, indent=2))
    else:
        for row in results:
            print(f"  {row['vmid']}: {row['status']}")
    return 0


def _cmd_normalize(args: argparse.Namespace) -> int:
    vmids = _parse_vmids(args.vmid, "vmid") if args.vmid else None
    results = clone.normalize_pending(vmids, lock=_lock_options(args))
    if args.json:
        print(json.dumps(results, indent=2))
    else:
        if not results:
            print("nothing to normalize")
        for row in results:
            line = f"  {row['vmid']}: {row['status']}"
            print(f"{line}: {row['error']}" if row.get("error") else line)
    return 0 if all(row["status"] == "done" for row in results) else 7


def _cmd_queue(args: argparse.Namespace) -> int:
    jobs = locks.list_jobs()
    if args.json:
        # Proxmox's return schema treats optional fields as absent, not null.
        rows = [{k: v for k, v in job.to_dict().items() if v is not None} for job in jobs]
        print(json.dumps(rows, indent=2))
        return 0
    if not jobs:
        print("no hotclone jobs")
        return 0
    now = time.time()
    for job in jobs:
        since = job.started_at if job.started_at is not None else job.created_at
        vms = ",".join(str(v) for v in sorted(job.vmids))
        print(f"  {job.describe()}: {job.state} for {now - since:.0f}s, VMs {vms}")
        for blocker in job.waiting_on:
            print(f"    waiting for {blocker}")
    return 0


def _parse_vmids(value: str, label: str) -> list[int]:
    out: list[int] = []
    for part in value.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            vmid = int(part)
        except ValueError as exc:
            raise ValidationError(f"{label}: {part!r} is not a VMID") from exc
        if vmid <= 0:
            raise ValidationError(f"{label}: VMID must be positive")
        out.append(vmid)
    if not out:
        raise ValidationError(f"{label}: at least one VMID is required")
    return out


def _source_storage(vmid: int) -> str | None:
    config = proxmox.vm_config(vmid)
    for disk in proxmox.disk_volumes(config):
        volume = disk["volume"]
        if ":" in volume:
            return volume.split(":", 1)[0]
    return None
