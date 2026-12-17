import tempfile
import unittest
from pathlib import Path
from unittest import mock

from hotclone import clone, locks, normalize, pveconfig, storage
from hotclone.qmp import QMPError

ORIGIN = "/dev/pve/vm-111-disk-0"
NATIVE = "/dev/pve/vm-201-disk-0"


class FakeVM:
    """Just enough of QEMU's block graph and job API for normalization."""

    def __init__(self, vmid, nodes, fail_job=None):
        self.vmid = vmid
        self.nodes = nodes
        self.jobs: dict[str, dict] = {}
        self.calls: list[tuple[str, dict]] = []
        self.fail_job = fail_job
        self.stuck = False

    def command(self, name, **args):
        self.calls.append((name, args))
        if name == "query-named-block-nodes":
            return {"return": [dict(n) for n in self.nodes]}
        if name == "query-block":
            return {"return": [{"device": "", "inserted": {"node-name": "drive-virtio0"}}]}
        if name == "blockdev-add":
            self.nodes.append({"node-name": args["node-name"], "drv": args["driver"], "file": args["file"]["filename"]})
        elif name == "blockdev-del":
            names = [n["node-name"] for n in self.nodes]
            if args["node-name"] not in names:
                raise QMPError("not found")
            self.nodes = [n for n in self.nodes if n["node-name"] != args["node-name"]]
        elif name in ("blockdev-mirror", "block-commit"):
            self.jobs[args["job-id"]] = {"id": args["job-id"], "status": "running", "args": args, "polls": 0}
        elif name == "query-jobs":
            out = []
            for job in self.jobs.values():
                if not self.stuck:
                    job["polls"] += 1
                if job["status"] == "running" and job["polls"] > 1:
                    job["status"] = "ready"
                row = {k: v for k, v in job.items() if k in ("id", "status", "error")}
                out.append({**row, "current-progress": job["polls"] << 20, "total-progress": 4 << 20})
            return {"return": out}
        elif name == "job-complete":
            job = self.jobs[args["id"]]
            job["status"] = "concluded"
            if self.fail_job == args["id"]:
                job["error"] = "Input/output error"
            else:
                self._pivot(job["args"])
        elif name == "job-cancel":
            self.jobs[args["id"]].update(status="concluded", error="cancelled")
        elif name == "job-dismiss":
            del self.jobs[args["id"]]
        return {"return": {}}

    def _pivot(self, args):
        if "target" in args:
            self.nodes = [n for n in self.nodes if n["node-name"] != args.get("replaces")] + []
        else:
            self.nodes = [n for n in self.nodes if n["node-name"] != args["top-node"]]

    def names(self):
        return [name for name, _ in self.calls]

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass


class NormalizeTests(unittest.TestCase):
    def setUp(self):
        tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(tempdir.cleanup)
        self.root = Path(tempdir.name)
        scratch = self.root / "scratch"
        (scratch / "images/111").mkdir(parents=True)
        (scratch / "images/201").mkdir(parents=True)
        self.source_overlay = scratch / "images/111/vm-111-disk-0.hotclone-1-abc.qcow2"
        self.target_overlay = scratch / "images/201/vm-201-disk-0.qcow2"
        self.source_overlay.write_text("x")
        self.target_overlay.write_text("x")
        self.config_dir = self.root / "conf"
        self.config_dir.mkdir()
        (self.config_dir / "111.conf").write_text(
            "name: src\nvirtio0: scratch:111/vm-111-disk-0.hotclone-1-abc.qcow2,discard=on,size=32G\n"
        )
        (self.config_dir / "201.conf").write_text(
            "name: dst\nvirtio0: scratch:201/vm-201-disk-0.qcow2,discard=on,size=32G\n"
        )
        configs = {
            "scratch": {"storage": "scratch", "type": "dir", "path": str(scratch), "content": "images"},
            "local-lvm": {"storage": "local-lvm", "type": "lvmthin", "vgname": "pve", "thinpool": "data", "content": "images"},
            "vm-storage": {"storage": "vm-storage", "type": "lvm", "vgname": "pve", "content": "images"},
        }
        statuses = {name: {"status": "active"} for name in configs}
        self.state_dir = self.root / "state"
        self.lvs: set[str] = set()
        self.run_calls: list[list[str]] = []
        self.running = {111: True, 201: True}
        self.exists = {111: True, 201: True}
        self.source = FakeVM(111, [
            {"node-name": "drive-virtio0", "drv": "throttle", "file": "json:{}"},
            {"node-name": "hc-abc-0", "drv": "qcow2", "file": str(self.source_overlay)},
            {"node-name": "forigin", "drv": "raw", "file": ORIGIN},
        ])
        self.target = FakeVM(201, [
            {"node-name": "drive-virtio0", "drv": "throttle", "file": "json:{}"},
            {"node-name": "ftarget", "drv": "qcow2", "file": str(self.target_overlay),
             "cache": {"direct": True, "no-flush": False}, "detect_zeroes": "unmap"},
        ])
        vms = {111: self.source, 201: self.target}

        def lv_info(vg, name):
            if name in self.lvs:
                return storage.lvm.LogicalVolume(vg, name, "Vwi-a-tz--", 1, "data", 0.0, None)
            return None

        def run(args, timeout=None, check=True):
            self.run_calls.append(args)
            return mock.Mock(returncode=0, stdout="", stderr="")

        patches = [
            mock.patch.object(normalize, "STATE_DIR", self.state_dir),
            mock.patch.object(normalize, "JOB_POLL_INTERVAL", 0.0),
            mock.patch.object(normalize, "QMPClient", side_effect=lambda vmid: vms[vmid]),
            mock.patch.object(pveconfig, "CONFIG_DIR", self.config_dir),
            mock.patch.object(pveconfig.os, "fchown"),
            mock.patch.object(locks, "PVE_LOCK_DIR", self.root / "lock"),
            mock.patch.object(storage, "_storage_tables", return_value=(configs, statuses)),
            mock.patch.object(storage.lvm, "lv_info", side_effect=lv_info),
            mock.patch.object(storage.lvm, "thin_snapshot", side_effect=lambda vg, o, n: self.lvs.add(n)),
            mock.patch.object(storage.lvm, "remove", side_effect=lambda vg, n: self.lvs.discard(n)),
            mock.patch.object(storage.lvm, "activate"),
            mock.patch.object(storage.lvm, "create", side_effect=lambda vg, n, size: self.lvs.add(n)),
            mock.patch.object(normalize.proxmox, "virtual_size", return_value=34359738368),
            mock.patch.object(normalize.proxmox, "run", side_effect=run),
            mock.patch.object(normalize.proxmox, "vm_exists", side_effect=lambda v: self.exists[v]),
            mock.patch.object(normalize.proxmox, "vm_is_running", side_effect=lambda v: self.running[v]),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.reports: list[str] = []

    def state(self, storage_name="local-lvm"):
        return normalize.State(
            source_vmid=111,
            target_vmid=201,
            disks=[
                normalize.DiskState(
                    key="virtio0",
                    storage=storage_name,
                    origin_volume=f"{storage_name}:vm-111-disk-0",
                    origin_path=ORIGIN,
                    source_overlay_volume="scratch:111/vm-111-disk-0.hotclone-1-abc.qcow2",
                    source_overlay_path=str(self.source_overlay),
                    target_overlay_volume="scratch:201/vm-201-disk-0.qcow2",
                    target_overlay_path=str(self.target_overlay),
                    target_volume=f"{storage_name}:vm-201-disk-0",
                    target_vg="pve",
                    target_lv="vm-201-disk-0",
                )
            ],
        )

    def config(self, vmid):
        return (self.config_dir / f"{vmid}.conf").read_text()

    def test_running_vms_end_on_native_volumes(self):
        normalize.run(self.state(), report=self.reports.append)

        self.assertIn("vm-201-disk-0", self.lvs)
        self.assertIn("virtio0: local-lvm:vm-201-disk-0,discard=on,size=32G", self.config(201))
        self.assertIn("virtio0: local-lvm:vm-111-disk-0,discard=on,size=32G", self.config(111))
        self.assertFalse(self.target_overlay.exists())
        self.assertFalse(self.source_overlay.exists())
        self.assertEqual(normalize.pending_targets(), [])

        add = dict(self.target.calls)["blockdev-add"]
        self.assertEqual(add["file"], {"driver": "host_device", "filename": NATIVE})
        self.assertEqual((add["discard"], add["detect-zeroes"]), ("unmap", "unmap"))
        self.assertEqual(add["cache"], {"direct": True, "no-flush": False})
        mirror = dict(self.target.calls)["blockdev-mirror"]
        self.assertEqual(mirror["device"], "drive-virtio0")
        self.assertEqual(mirror["replaces"], "ftarget")
        self.assertEqual((mirror["sync"], mirror["copy-mode"]), ("top", "write-blocking"))
        self.assertIn(("blockdev-del", {"node-name": "ftarget"}), self.target.calls)

        commit = dict(self.source.calls)["block-commit"]
        self.assertEqual(
            (commit["device"], commit["top-node"], commit["base-node"]),
            ("drive-virtio0", "hc-abc-0", "forigin"),
        )
        self.assertEqual(len(self.reports), 3)

    def test_source_commits_only_after_target_left_the_origin(self):
        order = []
        self.target.command = self._recording(self.target, order, "target")
        self.source.command = self._recording(self.source, order, "source")
        normalize.run(self.state(), report=self.reports.append)
        self.assertLess(order.index(("target", "blockdev-del")), order.index(("source", "block-commit")))

    def _recording(self, vm, order, label):
        original = FakeVM.command.__get__(vm)

        def command(name, **args):
            order.append((label, name))
            return original(name, **args)

        return command

    def test_rerun_after_success_is_a_noop(self):
        normalize.run(self.state(), report=self.reports.append)
        self.source.calls.clear()
        self.target.calls.clear()
        normalize.run(self.state(), report=self.reports.append)
        self.assertNotIn("blockdev-mirror", self.target.names())
        self.assertNotIn("block-commit", self.source.names())

    def test_rolled_back_target_drops_orphan_lv_and_restores_source(self):
        self.exists[201] = False
        self.lvs.add("vm-201-disk-0")
        normalize.run(self.state(), report=self.reports.append)
        self.assertNotIn("vm-201-disk-0", self.lvs)
        self.assertEqual(self.target.calls, [])
        self.assertIn("virtio0: local-lvm:vm-111-disk-0", self.config(111))

    def test_stopped_vms_are_normalized_with_qemu_img(self):
        self.running = {111: False, 201: False}
        normalize.run(self.state(), report=self.reports.append)
        self.assertEqual(
            self.run_calls,
            [
                ["qemu-img", "rebase", "-u", "-f", "qcow2", "-b", NATIVE, "-F", "raw", str(self.target_overlay)],
                ["qemu-img", "commit", "-f", "qcow2", str(self.target_overlay)],
                ["qemu-img", "commit", "-f", "qcow2", str(self.source_overlay)],
            ],
        )
        self.assertEqual(
            [c.args for c in storage.lvm.activate.call_args_list],
            [("pve", "vm-201-disk-0"), ("pve", "vm-111-disk-0")],
        )
        self.assertIn("local-lvm:vm-201-disk-0", self.config(201))
        self.assertIn("local-lvm:vm-111-disk-0", self.config(111))

    def test_failed_mirror_keeps_both_vms_on_overlays(self):
        self.target.fail_job = "hc-mirror-virtio0"
        with self.assertRaisesRegex(normalize.NormalizeError, "Input/output error"):
            normalize.run(self.state(), report=self.reports.append)
        self.assertIn("scratch:201/vm-201-disk-0.qcow2", self.config(201))
        self.assertIn("scratch:111/", self.config(111))
        self.assertTrue(self.target_overlay.exists())
        self.assertNotIn("block-commit", self.source.names())
        self.assertIn(("blockdev-del", {"node-name": "hcn-virtio0"}), self.target.calls)
        self.assertEqual(normalize.pending_targets(), [201])

        self.target.fail_job = None
        self.target.nodes = [n for n in self.target.nodes if n["node-name"] != "hcn-virtio0"]
        state = normalize.load(201)
        normalize.run(state, report=self.reports.append)
        self.assertIn("local-lvm:vm-201-disk-0", self.config(201))
        self.assertEqual(normalize.pending_targets(), [])

    def test_unexpected_config_is_refused(self):
        (self.config_dir / "201.conf").write_text("virtio0: other:201/x.qcow2\n")
        with self.assertRaisesRegex(normalize.NormalizeError, "expected scratch:201"):
            normalize.run(self.state(), report=self.reports.append)

    def test_adopts_job_left_by_interrupted_run(self):
        self.lvs.add("vm-201-disk-0")
        self.target.nodes.append({"node-name": "hcn-virtio0", "drv": "raw", "file": NATIVE})
        self.target.jobs["hc-mirror-virtio0"] = {
            "id": "hc-mirror-virtio0",
            "status": "ready",
            "args": {"target": "hcn-virtio0", "replaces": "ftarget"},
            "polls": 5,
        }
        normalize.run(self.state(), report=self.reports.append)
        self.assertNotIn("blockdev-mirror", self.target.names())
        self.assertNotIn("blockdev-add", self.target.names())
        self.assertIn("local-lvm:vm-201-disk-0", self.config(201))

    def test_normalize_pending_under_job_lock(self):
        self.state().save()
        with mock.patch.object(locks, "LOCK_DIR", self.root / "locks"), mock.patch.object(
            locks, "JOBS_DIR", self.root / "jobs"
        ):
            rows = clone.normalize_pending(lock=clone.LockOptions(owner="root@pam"))
            self.assertEqual(rows, [{"vmid": 201, "source_vmid": 111, "status": "done"}])
            self.assertEqual(clone.normalize_pending(), [])
            self.target.fail_job = "hc-mirror-virtio0"
            (self.config_dir / "201.conf").write_text("virtio0: scratch:201/vm-201-disk-0.qcow2\n")
            self.target.nodes.append({"node-name": "ftarget", "drv": "qcow2", "file": str(self.target_overlay)})
            self.target_overlay.write_text("x")
            self.state().save()
            [row] = clone.normalize_pending([201])
        self.assertEqual(row["status"], "failed")
        self.assertIn("hotclone normalize --vmid 201", row["error"])

    def test_thick_lvm_copies_the_whole_disk_onto_a_new_lv(self):
        with mock.patch.object(storage.lvm, "thin_snapshot") as snap:
            normalize.run(self.state("vm-storage"), report=self.reports.append)
        snap.assert_not_called()
        storage.lvm.create.assert_called_once_with("pve", "vm-201-disk-0", 34359738368)
        normalize.proxmox.virtual_size.assert_called_once_with(str(self.target_overlay))
        add = dict(self.target.calls)["blockdev-add"]
        self.assertEqual(add["size"], 34359738368)
        mirror = dict(self.target.calls)["blockdev-mirror"]
        self.assertEqual((mirror["sync"], mirror["replaces"]), ("full", "ftarget"))
        self.assertIn("virtio0: vm-storage:vm-201-disk-0,discard=on", self.config(201))
        self.assertIn("virtio0: vm-storage:vm-111-disk-0,discard=on", self.config(111))
        self.assertIn("block-commit", self.source.names())

    def test_thick_lvm_offline_converts_the_chain(self):
        self.running = {111: False, 201: False}
        normalize.run(self.state("vm-storage"), report=self.reports.append)
        self.assertEqual(
            self.run_calls[0],
            ["qemu-img", "convert", "-n", "-f", "qcow2", "-O", "raw", str(self.target_overlay), NATIVE],
        )
        self.assertEqual(self.run_calls[1], ["qemu-img", "commit", "-f", "qcow2", str(self.source_overlay)])

    def test_stalled_job_is_cancelled(self):
        self.target.stuck = True
        with mock.patch.object(normalize, "JOB_STALL_TIMEOUT", 0.0):
            with self.assertRaisesRegex(normalize.NormalizeError, "made no progress"):
                normalize.run(self.state("vm-storage"), report=self.reports.append)
        self.assertIn(("job-cancel", {"id": "hc-mirror-virtio0"}), self.target.calls)
        self.assertIn("scratch:111/", self.config(111))

    def test_job_progress_is_reported(self):
        with mock.patch.object(normalize, "JOB_REPORT_INTERVAL", 0.0):
            normalize.run(self.state("vm-storage"), report=self.reports.append)
        self.assertIn("  hc-mirror-virtio0 on VM 201: running 25% (1 of 4 MiB)", self.reports)

    def test_load_missing_state(self):
        with self.assertRaisesRegex(normalize.NormalizeError, "no pending normalization"):
            normalize.load(999)


if __name__ == "__main__":
    unittest.main()
