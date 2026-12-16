"""Server-side deconfliction of concurrent hotclone jobs.

Every clone and cleanup runs as a job that holds an exclusive lock on each VMID
it touches: the sources (QMP connection, migration state, source config
rewrite) and the targets (config creation, start, destroy). A job that needs a
VMID held by another job waits; it is never rejected for contention.

Waiting is first come, first served among jobs that share a VMID: a job only
tries its locks when no earlier live job overlaps it. Jobs that share no VMID
run concurrently.

The locks are ``flock`` locks, so they are released when the process exits,
even on a crash. The job registry is advisory: it orders waiters and lets
``hotclone queue`` and the Proxmox API report who is waiting on whom. Stale
entries from dead processes are dropped when the registry is read.
"""

from __future__ import annotations

import fcntl
import json
import os
import sys
import time
import uuid
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import IO, Any

from hotclone.errors import HotcloneError

LOCK_DIR = Path("/run/lock/hotclone")
JOBS_DIR = Path("/run/hotclone/jobs")
PVE_LOCK_DIR = Path("/var/lock/qemu-server")

POLL_INTERVAL = 0.2
REPORT_INTERVAL = 10.0
PVE_CONFIG_LOCK_TIMEOUT = 10.0

STATE_WAITING = "waiting"
STATE_RUNNING = "running"


class LockTimeout(HotcloneError):
    """The caller's --lock-timeout expired while waiting for another job."""

    exit_code = 6


@dataclass
class Job:
    id: str
    seq: int
    kind: str
    owner: str
    task: str | None
    sources: list[int]
    targets: list[int]
    state: str
    pid: int
    pid_start: str
    created_at: float
    started_at: float | None = None
    waiting_on: list[str] = field(default_factory=list)

    @property
    def vmids(self) -> set[int]:
        return set(self.sources) | set(self.targets)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Job":
        return cls(
            id=str(data["id"]),
            seq=int(data["seq"]),
            kind=str(data["kind"]),
            owner=str(data.get("owner") or ""),
            task=data.get("task"),
            sources=[int(v) for v in data.get("sources", [])],
            targets=[int(v) for v in data.get("targets", [])],
            state=str(data["state"]),
            pid=int(data["pid"]),
            pid_start=str(data.get("pid_start") or ""),
            created_at=float(data["created_at"]),
            started_at=data.get("started_at"),
            waiting_on=[str(v) for v in data.get("waiting_on", [])],
        )

    def describe(self) -> str:
        who = f" by {self.owner}" if self.owner else ""
        task = f" (task {self.task})" if self.task else ""
        return f"job {self.id} {self.kind}{who}{task}"


def default_owner() -> str:
    return os.environ.get("SUDO_USER") or os.environ.get("USER") or "cli"


@contextmanager
def job_lock(
    kind: str,
    *,
    sources: Iterable[int] = (),
    targets: Iterable[int] = (),
    owner: str | None = None,
    task: str | None = None,
    timeout: float | None = None,
    report: Callable[[str], None] | None = None,
    poll_interval: float = POLL_INTERVAL,
    report_interval: float = REPORT_INTERVAL,
) -> Iterator[Job]:
    """Register a job and hold the VMID locks it needs for the ``with`` body.

    ``timeout`` of ``None`` waits until the conflicting jobs finish.
    """
    emit = report or _stderr
    job = _register(kind, sorted(set(sources)), sorted(set(targets)), owner or default_owner(), task)
    held: list[IO[str]] = []
    try:
        waited = _acquire(job, held, timeout, emit, poll_interval, report_interval)
        job.state = STATE_RUNNING
        job.started_at = time.time()
        job.waiting_on = []
        _write_job(job)
        if waited >= poll_interval:
            emit(f"hotclone: {job.describe()} started after waiting {waited:.1f}s")
        yield job
    finally:
        for handle in reversed(held):
            _unlock(handle)
        _remove_job(job)


def list_jobs() -> list[Job]:
    """Return live jobs in queue order, dropping entries from dead processes."""
    with _registry_lock():
        return _live_jobs()


@contextmanager
def pve_config_lock(vmid: int, timeout: float = PVE_CONFIG_LOCK_TIMEOUT) -> Iterator[None]:
    """Hold Proxmox's own per-VM config lock (``PVE::QemuConfig::lock_config``).

    This keeps hotclone's config writes from interleaving with ``qm set`` and
    other Proxmox config updates. Hold it only around a write: ``vm_start``
    takes the same lock.
    """
    PVE_LOCK_DIR.mkdir(parents=True, exist_ok=True)
    path = PVE_LOCK_DIR / f"lock-{vmid}.conf"
    handle = open(path, "a+", encoding="utf-8")
    try:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise LockTimeout(
                        f"timed out after {timeout:.0f}s waiting for the Proxmox config lock of VM {vmid}"
                    ) from None
                time.sleep(0.05)
        yield
    finally:
        _unlock(handle)


def _acquire(
    job: Job,
    held: list[IO[str]],
    timeout: float | None,
    emit: Callable[[str], None],
    poll_interval: float,
    report_interval: float,
) -> float:
    started = time.monotonic()
    deadline = None if timeout is None else started + timeout
    last_report: float | None = None
    last_blockers: list[str] = []

    while True:
        blockers = _earlier_conflicts(job)
        if not blockers:
            blocker = _try_lock_all(job, held)
            if blocker is None:
                return time.monotonic() - started
            blockers = [blocker]

        now = time.monotonic()
        if blockers != last_blockers:
            job.waiting_on = blockers
            _write_job(job)
        if blockers != last_blockers or last_report is None or now - last_report >= report_interval:
            emit(f"hotclone: {job.describe()} is waiting for {'; '.join(blockers)}")
            last_report = now
        last_blockers = blockers

        if deadline is not None and now >= deadline:
            raise LockTimeout(
                f"{job.describe()} waited {now - started:.0f}s for {'; '.join(blockers)}"
            )
        time.sleep(poll_interval)


def _earlier_conflicts(job: Job) -> list[str]:
    with _registry_lock():
        jobs = _live_jobs()
    out: list[str] = []
    for other in jobs:
        if other.id == job.id or other.seq > job.seq:
            continue
        shared = sorted(job.vmids & other.vmids)
        if shared:
            vms = ",".join(str(v) for v in shared)
            out.append(f"{other.describe()} [{other.state}] on VM {vms}")
    return out


def _try_lock_all(job: Job, held: list[IO[str]]) -> str | None:
    """Take every VMID lock in ascending order, or none of them.

    Returns a description of the blocker when a lock is busy. A busy lock with
    no earlier registered job means a holder outside the queue order (an older
    hotclone, or a job that registered between our checks).
    """
    LOCK_DIR.mkdir(parents=True, exist_ok=True)
    for vmid in sorted(job.vmids):
        handle = open(LOCK_DIR / f"vm-{vmid}.lock", "a+", encoding="utf-8")
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            handle.close()
            for taken in reversed(held):
                _unlock(taken)
            held.clear()
            return f"another hotclone job holding VM {vmid}"
        held.append(handle)
    return None


def _register(
    kind: str, sources: list[int], targets: list[int], owner: str, task: str | None
) -> Job:
    with _registry_lock():
        seq_path = JOBS_DIR / "seq"
        try:
            seq = int(seq_path.read_text(encoding="utf-8").strip() or "0") + 1
        except (OSError, ValueError):
            seq = 1
        _atomic_write(seq_path, f"{seq}\n")
        pid = os.getpid()
        job = Job(
            id=uuid.uuid4().hex[:12],
            seq=seq,
            kind=kind,
            owner=owner,
            task=task,
            sources=sources,
            targets=targets,
            state=STATE_WAITING,
            pid=pid,
            pid_start=_pid_start(pid),
            created_at=time.time(),
        )
        _atomic_write(_job_path(job.id), json.dumps(job.to_dict()))
        return job


def _write_job(job: Job) -> None:
    with _registry_lock():
        _atomic_write(_job_path(job.id), json.dumps(job.to_dict()))


def _remove_job(job: Job) -> None:
    with _registry_lock():
        try:
            _job_path(job.id).unlink()
        except FileNotFoundError:
            pass


def _live_jobs() -> list[Job]:
    """Read the registry. The caller holds the registry lock."""
    jobs: list[Job] = []
    if not JOBS_DIR.is_dir():
        return jobs
    for path in JOBS_DIR.glob("*.json"):
        try:
            job = Job.from_dict(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError, KeyError, TypeError):
            _unlink_quietly(path)
            continue
        if not _pid_alive(job.pid, job.pid_start):
            _unlink_quietly(path)
            continue
        jobs.append(job)
    jobs.sort(key=lambda j: j.seq)
    return jobs


@contextmanager
def _registry_lock() -> Iterator[None]:
    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    handle = open(JOBS_DIR / "registry.lock", "a+", encoding="utf-8")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        _unlock(handle)


def _job_path(job_id: str) -> Path:
    return JOBS_DIR / f"{job_id}.json"


def _atomic_write(path: Path, text: str) -> None:
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _unlink_quietly(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


def _unlock(handle: IO[str]) -> None:
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    handle.close()


def _pid_start(pid: int) -> str:
    """Process start time from /proc, so a reused PID is not mistaken for a live job."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except OSError:
        return ""
    fields = stat.rsplit(")", 1)[-1].split()
    return fields[19] if len(fields) > 19 else ""


def _pid_alive(pid: int, pid_start: str) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return not pid_start or _pid_start(pid) == pid_start


def _stderr(message: str) -> None:
    print(message, file=sys.stderr, flush=True)
