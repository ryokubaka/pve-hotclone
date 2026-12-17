import tempfile
import unittest
from pathlib import Path
from unittest import mock

from hotclone import qemu_instant, storage
from hotclone.errors import CloneError
from hotclone.plan import ClonePlan, CloneTarget
from hotclone.qmp import QMPError

SOURCE_CONFIG = {
    "name": "src",
    "virtio0": "local:111/vm-111-disk-0.qcow2,discard=on,size=32G",
    "scsi1": "local:111/vm-111-disk-1.raw,size=8G",
    "ide2": "none,media=cdrom",
}


class FakeQMP:
    instances: dict[int, "FakeQMP"] = {}
    fail_snapshot_on: set[str] = set()
    nodes: list[dict] = []

    def __init__(self, vmid, timeout=60.0):
        self.vmid = vmid
        self.calls: list[tuple[str, dict]] = []
        self.migration = "none"
        FakeQMP.instances.setdefault(vmid, self)

    def command(self, name, **args):
        self.calls.append((name, args))
        if name == "query-named-block-nodes":
            return {"return": FakeQMP.nodes}
        if name == "query-migrate":
            return {"return": {"status": self.migration}}
        if name == "migrate":
            self.migration = "pre-switchover"
        if name == "migrate-continue":
            self.migration = "completed"
        if name == "migrate_cancel":
            self.migration = "cancelled"
        if name == "blockdev-snapshot-sync" and args["node-name"] in FakeQMP.fail_snapshot_on:
            raise QMPError(f"snapshot of {args['node-name']} failed")
        if name == "query-status":
            return {"return": {"status": "running"}}
        return {"return": {}}

    def names(self):
        return [name for name, _ in self.calls]

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class InstantCloneCase(unittest.TestCase):
    def setUp(self):
        tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(tempdir.cleanup)
        self.root = Path(tempdir.name)
        self.src0 = str(self.root / "local/images/111/vm-111-disk-0.qcow2")
        self.src1 = str(self.root / "local/images/111/vm-111-disk-1.raw")
        FakeQMP.instances = {}
        FakeQMP.fail_snapshot_on = set()
        FakeQMP.nodes = [
            {"node-name": "drive-virtio0", "drv": "throttle", "file": "json:{...}"},
            {"node-name": "f-virtio0", "drv": "qcow2", "file": self.src0},
            {"node-name": "e-virtio0", "drv": "file", "file": self.src0},
            {"node-name": "f-scsi1", "drv": "raw", "file": self.src1},
            {"node-name": "e-scsi1", "drv": "file", "file": self.src1},
        ]
        self.qemu_img: list[list[str]] = []
        self.rewrites: list[dict] = []
        self.written: dict[int, dict] = {}

        def run(args, timeout=None, check=True):
            if args[0] == "qemu-img":
                self.qemu_img.append(args)
                Path(args[-1]).write_text("qcow2", encoding="utf-8")
            return mock.Mock(returncode=0, stdout="", stderr="")

        configs = {
            "local": {"storage": "local", "type": "dir", "path": str(self.root / "local"), "content": "images"},
            "ludus": {"storage": "ludus", "type": "cifs", "path": str(self.root / "ludus"), "content": "images"},
            "local-lvm": {"storage": "local-lvm", "type": "lvmthin", "vgname": "pve", "thinpool": "data", "content": "images"},
            "vm-storage": {"storage": "vm-storage", "type": "lvm", "vgname": "vms", "content": "images"},
        }
        statuses = {name: {"name": name, "status": "active"} for name in configs}

        def start_targets(prepared):
            for prep in prepared:
                prep.target_started = True

        self.configs = configs
        self.paths = {
            "local:111/vm-111-disk-0.qcow2": self.src0,
            "local:111/vm-111-disk-1.raw": self.src1,
        }
        formats = {self.src0: "qcow2", self.src1: "raw"}
        patches = [
            mock.patch.object(qemu_instant, "QMPClient", FakeQMP),
            mock.patch.object(qemu_instant.proxmox, "run", side_effect=run),
            mock.patch.object(qemu_instant.proxmox, "volume_path", side_effect=self.pvesm_path),
            mock.patch.object(qemu_instant.proxmox, "disk_format", side_effect=formats.__getitem__),
            mock.patch.object(qemu_instant.proxmox, "guest_set_time", return_value=(True, "")),
            mock.patch.object(qemu_instant.proxmox, "vm_exists", return_value=True),
            mock.patch.object(qemu_instant.proxmox, "vm_is_running", return_value=True),
            mock.patch.object(qemu_instant.proxmox, "qm_stop"),
            mock.patch.object(qemu_instant.proxmox, "qm_destroy"),
            mock.patch.object(storage, "_storage_tables", return_value=(configs, statuses)),
            mock.patch.object(qemu_instant.lvm, "lv_info", return_value=None),
            mock.patch.object(qemu_instant, "_start_targets", side_effect=start_targets),
            mock.patch.object(qemu_instant.pveconfig, "read_config", return_value=dict(SOURCE_CONFIG)),
            mock.patch.object(
                qemu_instant.pveconfig,
                "build_target_config",
                side_effect=lambda source, target, disks: {"disks": disks},
            ),
            mock.patch.object(
                qemu_instant.pveconfig,
                "write_config",
                side_effect=lambda vmid, cfg: self.written.__setitem__(vmid, cfg),
            ),
            mock.patch.object(
                qemu_instant.pveconfig,
                "rewrite_disk_volumes",
                side_effect=lambda vmid, repl: self.rewrites.append(dict(repl)),
            ),
            mock.patch.object(qemu_instant.pveconfig, "config_path", return_value=self.root / "none.conf"),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def pvesm_path(self, volume):
        """``pvesm path``: known disks, else a file volume under its content dir."""
        if volume in self.paths:
            return self.paths[volume]
        name, _, rest = volume.partition(":")
        cfg = self.configs[name]
        subdir = dict(cfg.get("content-dirs") or {}).get("images", "images")
        return str(Path(cfg["path"]) / subdir / rest)

    def plan(self):
        return ClonePlan(
            node="ludus",
            storage="local",
            targets=[CloneTarget(source_vmid=111, target_vmid=201, name="t1")],
        )


class InstantCloneTests(InstantCloneCase):
    def test_clone_qcow2_and_raw_disks(self):
        results = qemu_instant.clone_set(self.plan())
        self.assertEqual([r.target_vmid for r in results], [201])

        creates = {args[-1]: args for args in self.qemu_img}
        target0 = str(self.root / "local/images/201/vm-201-disk-0.qcow2")
        target1 = str(self.root / "local/images/201/vm-201-disk-1.qcow2")
        self.assertEqual(creates[target0][creates[target0].index("-F") + 1], "qcow2")
        self.assertEqual(creates[target1][creates[target1].index("-F") + 1], "raw")
        self.assertEqual(
            self.written[201]["disks"],
            {"virtio0": "local:201/vm-201-disk-0.qcow2", "scsi1": "local:201/vm-201-disk-1.qcow2"},
        )

        source = FakeQMP.instances[111]
        snapshots = [args for name, args in source.calls if name == "blockdev-snapshot-sync"]
        self.assertEqual([s["node-name"] for s in snapshots], ["f-virtio0", "f-scsi1"])
        self.assertTrue(all(s["mode"] == "existing" for s in snapshots))
        for snap in snapshots:
            self.assertIn(snap["snapshot-file"], creates, "source overlay is created before the pause")
        self.assertLess(source.names().index("query-named-block-nodes"), source.names().index("migrate"))

        self.assertEqual(len(self.rewrites), 1)
        self.assertEqual(set(self.rewrites[0]), {"virtio0", "scsi1"})
        self.assertTrue(self.rewrites[0]["scsi1"].startswith("local:111/vm-111-disk-1.hotclone-"))

    def test_partial_freeze_rewrites_frozen_disk_and_removes_unused_overlay(self):
        FakeQMP.fail_snapshot_on = {"f-scsi1"}
        with self.assertRaisesRegex(CloneError, "snapshot of f-scsi1 failed"):
            qemu_instant.clone_set(self.plan())

        self.assertEqual(len(self.rewrites), 1)
        self.assertEqual(list(self.rewrites[0]), ["virtio0"])
        overlays = [Path(a[-1]) for a in self.qemu_img if "hotclone-" in a[-1]]
        frozen = [p for p in overlays if "disk-0" in p.name]
        unused = [p for p in overlays if "disk-1" in p.name]
        self.assertTrue(frozen[0].exists(), "the source runs on the frozen disk's overlay")
        self.assertFalse(unused[0].exists())
        source = FakeQMP.instances[111]
        self.assertIn("migrate_cancel", source.names())
        self.assertEqual(source.names()[-1], "cont")
        qemu_instant.proxmox.qm_destroy.assert_called_once_with(201)

    def test_failure_before_freeze_removes_all_source_overlays(self):
        FakeQMP.nodes = [n for n in FakeQMP.nodes if n["drv"] != "raw"]
        with self.assertRaisesRegex(CloneError, "could not find the block node"):
            qemu_instant.clone_set(self.plan())
        self.assertEqual(self.rewrites, [])
        for args in self.qemu_img:
            if "hotclone-" in args[-1]:
                self.assertFalse(Path(args[-1]).exists())

    def test_raw_efi_disk_is_rejected(self):
        config = dict(SOURCE_CONFIG, efidisk0="local:111/vm-111-disk-1.raw,size=4M")
        config.pop("scsi1")
        with mock.patch.object(qemu_instant.pveconfig, "read_config", return_value=config):
            with self.assertRaisesRegex(CloneError, "efidisk0 is raw; the live clone needs qcow2"):
                qemu_instant.clone_set(self.plan())
        self.assertEqual(self.written, {})


class LvmThinCloneTests(InstantCloneCase):
    LV = "/dev/pve/vm-111-disk-0"

    def setUp(self):
        super().setUp()
        config = {"name": "src", "virtio0": "local-lvm:vm-111-disk-0,discard=on,size=32G", "scsi1": SOURCE_CONFIG["scsi1"]}
        FakeQMP.nodes = [
            {"node-name": "drive-virtio0", "drv": "throttle", "file": "json:{...}"},
            {"node-name": "f-virtio0", "drv": "raw", "file": self.LV},
            {"node-name": "f-scsi1", "drv": "raw", "file": self.src1},
        ]
        self.paths.update({"local-lvm:vm-111-disk-0": self.LV, "local:111/vm-111-disk-1.raw": self.src1})
        formats = {self.LV: "raw", self.src1: "raw"}
        self.states = []
        for patcher in (
            mock.patch.object(qemu_instant.pveconfig, "read_config", return_value=config),
            mock.patch.object(qemu_instant.proxmox, "disk_format", side_effect=formats.__getitem__),
            mock.patch.object(qemu_instant.normalize, "run", side_effect=self.states.append),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def plan(self):
        return ClonePlan(
            node="ludus",
            storage="local-lvm",
            targets=[CloneTarget(source_vmid=111, target_vmid=201, name="t1")],
        )

    def test_lvm_disk_freezes_onto_scratch_and_is_normalized(self):
        results = qemu_instant.clone_set(self.plan())
        self.assertEqual(results[0].warnings, [])

        # The LVM disk freezes onto scratch overlays (local); the file disk
        # stays on its own storage because local-lvm cannot hold overlays.
        self.assertEqual(
            self.written[201]["disks"],
            {"virtio0": "local:201/vm-201-disk-0.qcow2", "scsi1": "local:201/vm-201-disk-1.qcow2"},
        )
        lvm_overlay = [a for a in self.qemu_img if a[-1].endswith("vm-201-disk-0.qcow2")][0]
        self.assertEqual(lvm_overlay[lvm_overlay.index("-b") + 1], self.LV)
        self.assertEqual(lvm_overlay[lvm_overlay.index("-F") + 1], "raw")
        self.assertTrue(self.rewrites[0]["virtio0"].startswith("local:111/vm-111-disk-0.hotclone-"))

        [state] = self.states
        [disk] = state.disks
        self.assertEqual((state.source_vmid, state.target_vmid), (111, 201))
        self.assertEqual(disk.key, "virtio0")
        self.assertEqual(disk.origin_volume, "local-lvm:vm-111-disk-0")
        self.assertEqual(disk.target_volume, "local-lvm:vm-201-disk-0")
        self.assertEqual((disk.target_vg, disk.target_lv), ("pve", "vm-201-disk-0"))
        self.assertEqual(disk.target_overlay_volume, "local:201/vm-201-disk-0.qcow2")
        self.assertEqual(disk.source_overlay_volume, self.rewrites[0]["virtio0"])

    def test_scratch_storage_from_plan(self):
        plan = self.plan()
        plan.scratch_storage = "ludus"
        qemu_instant.clone_set(plan)
        self.assertEqual(self.written[201]["disks"]["virtio0"], "ludus:201/vm-201-disk-0.qcow2")
        self.assertTrue(self.rewrites[0]["virtio0"].startswith("ludus:111/"))

    def test_scratch_storage_honors_content_dirs(self):
        self.configs["ludus"]["content-dirs"] = {"images": "vms", "iso": "iso"}
        plan = self.plan()
        plan.scratch_storage = "ludus"
        qemu_instant.clone_set(plan)
        ludus = self.root / "ludus"
        self.assertTrue((ludus / "vms/201/vm-201-disk-0.qcow2").exists())
        self.assertTrue(any((ludus / "vms/111").glob("vm-111-disk-0.hotclone-*.qcow2")))
        self.assertFalse((ludus / "images").exists())
        self.assertEqual(self.written[201]["disks"]["virtio0"], "ludus:201/vm-201-disk-0.qcow2")

    def test_overlay_path_mismatch_creates_nothing(self):
        plan = self.plan()
        plan.scratch_storage = "ludus"

        def pvesm_path(volume):
            path = self.pvesm_path(volume)
            return path.replace("/ludus/images/", "/ludus/vms/")

        with mock.patch.object(qemu_instant.proxmox, "volume_path", side_effect=pvesm_path):
            with self.assertRaisesRegex(CloneError, "Proxmox resolves ludus:201/vm-201-disk-0.qcow2 to"):
                qemu_instant.clone_set(plan)
        self.assertFalse((self.root / "ludus").exists())
        self.assertEqual(self.qemu_img, [])
        self.assertEqual(self.written, {})

    def test_rollback_removes_overlay_dirs_it_created(self):
        plan = self.plan()
        plan.scratch_storage = "ludus"
        (self.root / "ludus").mkdir()
        with mock.patch.object(qemu_instant.pveconfig, "write_config", side_effect=OSError("pmxcfs")):
            with self.assertRaisesRegex(CloneError, "pmxcfs"):
                qemu_instant.clone_set(plan)
        self.assertEqual(list((self.root / "ludus").iterdir()), [])

    def test_normalize_failure_is_a_warning(self):
        with mock.patch.object(
            qemu_instant.normalize, "run", side_effect=qemu_instant.normalize.NormalizeError("pool full")
        ):
            results = qemu_instant.clone_set(self.plan())
        self.assertTrue(results[0].ok)
        self.assertEqual(results[0].warnings, ["pool full"])

    def test_existing_native_lv_is_refused(self):
        existing = storage.lvm.LogicalVolume("pve", "vm-201-disk-0", "Vwi-a-tz--", 1, "data", 0.0, None)
        with mock.patch.object(qemu_instant.lvm, "lv_info", return_value=existing):
            with self.assertRaisesRegex(CloneError, "LV pve/vm-201-disk-0 already exists"):
                qemu_instant.clone_set(self.plan())
        self.assertEqual(self.written, {})

    def test_rollback_after_partial_freeze_normalizes_frozen_source_disk(self):
        FakeQMP.fail_snapshot_on = {"f-scsi1"}
        with self.assertRaisesRegex(CloneError, "snapshot of f-scsi1 failed"):
            qemu_instant.clone_set(self.plan())
        qemu_instant.proxmox.qm_destroy.assert_called_once_with(201)
        [state] = self.states
        self.assertEqual([d.key for d in state.disks], ["virtio0"])

    def test_failure_before_freeze_needs_no_normalization(self):
        FakeQMP.nodes = [n for n in FakeQMP.nodes if n["node-name"] != "f-scsi1"]
        with self.assertRaisesRegex(CloneError, "could not find the block node"):
            qemu_instant.clone_set(self.plan())
        self.assertEqual(self.states, [])


class ThickLvmCloneTests(InstantCloneCase):
    LV = "/dev/vms/vm-111-disk-0"
    GIB = 1 << 30

    def setUp(self):
        super().setUp()
        config = {"name": "src", "virtio0": "vm-storage:vm-111-disk-0,size=32G", "virtio1": "vm-storage:vm-111-disk-1,size=8G"}
        lv1 = "/dev/vms/vm-111-disk-1"
        FakeQMP.nodes = [
            {"node-name": "f-virtio0", "drv": "raw", "file": self.LV},
            {"node-name": "f-virtio1", "drv": "raw", "file": lv1},
        ]
        self.paths.update({"vm-storage:vm-111-disk-0": self.LV, "vm-storage:vm-111-disk-1": lv1})
        sizes = {self.LV: 32 * self.GIB, lv1: 8 * self.GIB}
        self.states = []
        for patcher in (
            mock.patch.object(qemu_instant.pveconfig, "read_config", return_value=config),
            mock.patch.object(qemu_instant.proxmox, "disk_format", return_value="raw"),
            mock.patch.object(qemu_instant.proxmox, "virtual_size", side_effect=sizes.__getitem__),
            mock.patch.object(qemu_instant.normalize, "run", side_effect=self.states.append),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def plan(self):
        return ClonePlan(
            node="ludus",
            storage="vm-storage",
            targets=[CloneTarget(source_vmid=111, target_vmid=201, name="t1")],
        )

    def test_thick_lvm_disks_are_normalized_onto_new_lvs(self):
        with mock.patch.object(storage.lvm, "vg_free_bytes", return_value=40 * self.GIB):
            qemu_instant.clone_set(self.plan())
        self.assertEqual(
            self.written[201]["disks"],
            {"virtio0": "local:201/vm-201-disk-0.qcow2", "virtio1": "local:201/vm-201-disk-1.qcow2"},
        )
        [state] = self.states
        self.assertEqual(
            [(d.target_volume, d.target_vg) for d in state.disks],
            [("vm-storage:vm-201-disk-0", "vms"), ("vm-storage:vm-201-disk-1", "vms")],
        )

    def test_clone_is_refused_when_the_volume_group_cannot_hold_the_copies(self):
        with mock.patch.object(storage.lvm, "vg_free_bytes", return_value=39 * self.GIB):
            with self.assertRaisesRegex(CloneError, "has 41875931136 bytes free; the clone needs 42949672960"):
                qemu_instant.clone_set(self.plan())
        self.assertEqual(self.written, {})
        self.assertEqual(self.states, [])
        for args in self.qemu_img:
            self.assertFalse(Path(args[-1]).exists())


class HelperTests(unittest.TestCase):
    def test_disk_index(self):
        self.assertEqual(qemu_instant._disk_index("/x/vm-111-disk-3.qcow2", 0), 3)
        self.assertEqual(qemu_instant._disk_index("/x/vm-111-disk-4.raw", 0), 4)
        self.assertEqual(qemu_instant._disk_index("/dev/pve/vm-111-disk-5", 0), 5)
        self.assertEqual(qemu_instant._disk_index("/x/custom.img", 7), 7)

    def test_find_format_node_ignores_protocol_and_filter_nodes(self):
        qmp = mock.Mock()
        qmp.command.return_value = {
            "return": [
                {"node-name": "drive-scsi0", "drv": "throttle", "file": "/dev/pve/vm-1-disk-0"},
                {"node-name": "e0", "drv": "host_device", "file": "/dev/pve/vm-1-disk-0"},
                {"node-name": "f0", "drv": "raw", "file": "/dev/pve/vm-1-disk-0"},
            ]
        }
        self.assertEqual(qemu_instant._find_format_node(qmp, "/dev/pve/vm-1-disk-0"), "f0")


if __name__ == "__main__":
    unittest.main()
