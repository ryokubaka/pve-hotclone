import fcntl
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from hotclone import clone, locks
from hotclone.plan import ClonePlan, CloneTarget

FAST = {"poll_interval": 0.01, "report_interval": 0.05}


class LockDirsMixin:
    def setUp(self):
        tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(tempdir.cleanup)
        root = Path(tempdir.name)
        for name, sub in (("LOCK_DIR", "lock"), ("JOBS_DIR", "jobs"), ("PVE_LOCK_DIR", "pve")):
            patcher = mock.patch.object(locks, name, root / sub)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.reports: list[str] = []
        self.reports_lock = threading.Lock()

    def report(self, message: str) -> None:
        with self.reports_lock:
            self.reports.append(message)

    def run_job(self, name, events, hold, *, started=None, **kwargs):
        """Run a job in a thread; record when it starts and finishes holding its locks."""

        def body():
            with locks.job_lock(name, report=self.report, **FAST, **kwargs):
                events.append(("start", name))
                if started is not None:
                    started.set()
                time.sleep(hold)
                events.append(("end", name))

        thread = threading.Thread(target=body)
        thread.start()
        return thread

    def wait_for_jobs(self, count, timeout=2.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if len(locks.list_jobs()) >= count:
                return
            time.sleep(0.01)
        self.fail(f"expected {count} registered jobs")


class JobLockTests(LockDirsMixin, unittest.TestCase):
    def test_same_source_is_serialized_not_rejected(self):
        events: list[tuple[str, str]] = []
        first_started = threading.Event()
        first = self.run_job("a", events, 0.2, started=first_started, sources=[111], targets=[201])
        first_started.wait(2)
        second = self.run_job("b", events, 0.0, sources=[111], targets=[202])
        first.join(5)
        second.join(5)
        self.assertEqual(events, [("start", "a"), ("end", "a"), ("start", "b"), ("end", "b")])
        self.assertTrue(any("is waiting for" in line and "[running] on VM 111" in line for line in self.reports))
        self.assertTrue(any("started after waiting" in line for line in self.reports))

    def test_cleanup_waits_for_clone_of_same_target(self):
        events: list[tuple[str, str]] = []
        first_started = threading.Event()
        first = self.run_job("clone", events, 0.2, started=first_started, sources=[111], targets=[201])
        first_started.wait(2)
        second = self.run_job("cleanup", events, 0.0, targets=[201])
        first.join(5)
        second.join(5)
        self.assertEqual([e for e in events if e[0] == "start"], [("start", "clone"), ("start", "cleanup")])
        self.assertLess(events.index(("end", "clone")), events.index(("start", "cleanup")))

    def test_disjoint_jobs_run_concurrently(self):
        events: list[tuple[str, str]] = []
        a_started = threading.Event()
        b_started = threading.Event()
        a = self.run_job("a", events, 0.3, started=a_started, sources=[111], targets=[201])
        b = self.run_job("b", events, 0.3, started=b_started, sources=[112], targets=[202])
        self.assertTrue(a_started.wait(2))
        self.assertTrue(b_started.wait(2))
        a.join(5)
        b.join(5)
        self.assertLess(events.index(("start", "b")), events.index(("end", "a")))

    def test_waiters_are_first_come_first_served(self):
        # c only needs VM 112, which is free, but b registered first and also
        # needs 112, so c must not overtake b.
        events: list[tuple[str, str]] = []
        a_started = threading.Event()
        a = self.run_job("a", events, 0.3, started=a_started, sources=[111])
        a_started.wait(2)
        b = self.run_job("b", events, 0.05, sources=[111, 112])
        self.wait_for_jobs(2)
        c = self.run_job("c", events, 0.0, sources=[112])
        for thread in (a, b, c):
            thread.join(5)
        starts = [name for kind, name in events if kind == "start"]
        self.assertEqual(starts, ["a", "b", "c"])

    def test_overlapping_sets_do_not_deadlock(self):
        events: list[tuple[str, str]] = []
        threads = [
            self.run_job(f"j{i}", events, 0.02, sources=vmids)
            for i, vmids in enumerate([[111, 112], [112, 111], [112, 113], [113, 111]] * 3)
        ]
        for thread in threads:
            thread.join(10)
            self.assertFalse(thread.is_alive())
        self.assertEqual(len([e for e in events if e[0] == "end"]), len(threads))

    def test_lock_timeout_is_opt_in(self):
        started = threading.Event()
        events: list[tuple[str, str]] = []
        holder = self.run_job("a", events, 0.3, started=started, sources=[111])
        started.wait(2)
        with self.assertRaises(locks.LockTimeout):
            with locks.job_lock("b", sources=[111], timeout=0.05, report=self.report, **FAST):
                pass
        holder.join(5)
        self.assertEqual(locks.list_jobs(), [])

    def test_queue_reports_waiting_and_running(self):
        events: list[tuple[str, str]] = []
        started = threading.Event()
        a = self.run_job("clone-instant", events, 0.3, started=started, sources=[111], targets=[201], owner="alice@pam", task="UPID:a")
        started.wait(2)
        b = self.run_job("clone-instant", events, 0.0, sources=[111], targets=[202], owner="bob@pam")
        self.wait_for_jobs(2)
        time.sleep(0.05)
        jobs = locks.list_jobs()
        self.assertEqual([j.state for j in jobs], ["running", "waiting"])
        self.assertEqual(jobs[0].owner, "alice@pam")
        self.assertEqual(jobs[0].task, "UPID:a")
        self.assertIn("alice@pam", jobs[1].waiting_on[0])
        a.join(5)
        b.join(5)
        self.assertEqual(locks.list_jobs(), [])

    def test_stale_job_from_dead_process_is_ignored(self):
        locks.JOBS_DIR.mkdir(parents=True)
        stale = {
            "id": "dead00000000",
            "seq": 1,
            "kind": "clone-instant",
            "owner": "ghost",
            "task": None,
            "sources": [111],
            "targets": [201],
            "state": "running",
            "pid": 2**22 + 12345,
            "pid_start": "1",
            "created_at": 0.0,
        }
        (locks.JOBS_DIR / "dead00000000.json").write_text(json.dumps(stale), encoding="utf-8")
        with locks.job_lock("b", sources=[111], timeout=1.0, report=self.report, **FAST):
            pass
        self.assertFalse((locks.JOBS_DIR / "dead00000000.json").exists())
        self.assertEqual(self.reports, [])

    def test_job_is_removed_when_body_raises(self):
        with self.assertRaises(RuntimeError):
            with locks.job_lock("a", sources=[111], report=self.report, **FAST):
                raise RuntimeError("boom")
        self.assertEqual(locks.list_jobs(), [])
        with locks.job_lock("b", sources=[111], timeout=0.5, report=self.report, **FAST):
            pass


class PveConfigLockTests(LockDirsMixin, unittest.TestCase):
    def test_waits_for_proxmox_config_lock(self):
        locks.PVE_LOCK_DIR.mkdir(parents=True)
        path = locks.PVE_LOCK_DIR / "lock-111.conf"
        holder = open(path, "a+", encoding="utf-8")
        fcntl.flock(holder.fileno(), fcntl.LOCK_EX)
        threading.Timer(0.1, holder.close).start()
        started = time.monotonic()
        with locks.pve_config_lock(111, timeout=2.0):
            elapsed = time.monotonic() - started
        self.assertGreaterEqual(elapsed, 0.05)

    def test_times_out_on_stuck_proxmox_lock(self):
        locks.PVE_LOCK_DIR.mkdir(parents=True)
        holder = open(locks.PVE_LOCK_DIR / "lock-111.conf", "a+", encoding="utf-8")
        self.addCleanup(holder.close)
        fcntl.flock(holder.fileno(), fcntl.LOCK_EX)
        with self.assertRaises(locks.LockTimeout):
            with locks.pve_config_lock(111, timeout=0.1):
                pass


class CloneUsesJobLockTests(LockDirsMixin, unittest.TestCase):
    def plan(self):
        return ClonePlan(
            node="ludus",
            storage="local",
            targets=[CloneTarget(source_vmid=111, target_vmid=201, name="t1")],
        )

    def test_host_checks_run_inside_the_lock(self):
        seen = {}

        def validated(plan):
            seen["jobs"] = locks.list_jobs()

        with mock.patch.object(clone, "_validated", side_effect=validated), mock.patch(
            "hotclone.qemu_instant.clone_set", return_value=[]
        ) as clone_set:
            clone.clone_instant(self.plan(), lock=clone.LockOptions(owner="alice@pam", task="UPID:x"))
        clone_set.assert_called_once()
        self.assertEqual(len(seen["jobs"]), 1)
        job = seen["jobs"][0]
        self.assertEqual((job.state, job.sources, job.targets), ("running", [111], [201]))
        self.assertEqual((job.owner, job.task), ("alice@pam", "UPID:x"))

    def test_dry_run_takes_no_lock(self):
        with mock.patch.object(clone, "_validated"), mock.patch.object(locks, "job_lock") as job_lock:
            results = clone.clone_instant(self.plan(), dry_run=True)
        job_lock.assert_not_called()
        self.assertEqual([r.target_vmid for r in results], [201])

    def test_cleanup_takes_target_lock(self):
        seen = {}

        def cleanup_locked(vmids, force):
            seen["jobs"] = locks.list_jobs()
            return []

        with mock.patch.object(clone, "_cleanup_locked", side_effect=cleanup_locked):
            clone.cleanup([201, 202])
        self.assertEqual(seen["jobs"][0].targets, [201, 202])
        self.assertEqual(seen["jobs"][0].kind, "cleanup")


if __name__ == "__main__":
    unittest.main()
