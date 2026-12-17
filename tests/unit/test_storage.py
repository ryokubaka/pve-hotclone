import unittest
from pathlib import Path
from unittest import mock

from hotclone import storage
from hotclone.errors import HostError
from hotclone.plan import ClonePlan, CloneTarget

CONFIGS = [
    {"storage": "local", "type": "dir", "path": "/var/lib/vz", "content": "iso,images,vztmpl"},
    {"storage": "backup", "type": "dir", "path": "/mnt/backup", "content": "backup"},
    {"storage": "local-lvm", "type": "lvmthin", "vgname": "pve", "thinpool": "data", "content": "images,rootdir"},
    {"storage": "tank", "type": "zfspool", "pool": "tank", "content": "images"},
    {"storage": "nopath", "type": "dir", "content": "images"},
    {"storage": "ludus", "type": "cifs", "path": "/mnt/pve/ludus", "server": "nas", "share": "vms", "content": "images,iso"},
    {"storage": "share", "type": "cifs", "server": "nas", "share": "x", "content": "images"},
    {"storage": "nfsvm", "type": "nfs", "path": "/mnt/pve/nfsvm", "content": "images"},
    {"storage": "cifsiso", "type": "cifs", "path": "/mnt/pve/cifsiso", "content": "iso"},
    {"storage": "vm-storage", "type": "lvm", "vgname": "vms", "content": "images"},
    {"storage": "novg", "type": "lvm", "content": "images"},
]
STATUSES = [
    {"name": "local", "status": "active"},
    {"name": "backup", "status": "active"},
    {"name": "local-lvm", "status": "active"},
    {"name": "tank", "status": "active"},
    {"name": "nopath", "status": "inactive"},
    {"name": "ludus", "status": "active"},
    {"name": "share", "status": "active"},
    {"name": "nfsvm", "status": "active"},
    {"name": "cifsiso", "status": "active"},
    {"name": "vm-storage", "status": "active"},
    {"name": "novg", "status": "active"},
]


class StorageBackendTests(unittest.TestCase):
    def setUp(self):
        for name, value in (("storage_config", CONFIGS), ("storage_status", STATUSES)):
            patcher = mock.patch.object(storage.proxmox, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_backend_registry(self):
        self.assertIsInstance(storage.backend_for("dir"), storage.DirBackend)
        self.assertIsInstance(storage.backend_for("cifs"), storage.NetworkFileBackend)
        self.assertIsInstance(storage.backend_for("nfs"), storage.NetworkFileBackend)
        self.assertIsInstance(storage.backend_for("lvmthin"), storage.LvmThinBackend)
        self.assertIsNone(storage.backend_for("zfspool"))
        self.assertIsInstance(storage.backend_for("lvm"), storage.LvmBackend)
        self.assertEqual(storage.supported_types(), ["cifs", "dir", "lvm", "lvmthin", "nfs"])

    def test_reasons(self):
        rows = {info.name: info for info in storage.all_storage()}
        self.assertTrue(rows["local"].supported)
        self.assertIsNone(rows["local"].reason)
        self.assertEqual(rows["backup"].reason, "content does not include VM disk images")
        self.assertTrue(rows["local-lvm"].supported)
        self.assertIn("type zfspool is not supported", rows["tank"].reason)
        self.assertEqual(rows["nopath"].reason, "has no path")
        self.assertIn("reason", rows["local"].to_dict())

    def test_overlay_location(self):
        location = storage.overlay_location("local")
        self.assertEqual(location.image_dir(201), Path("/var/lib/vz/images/201"))
        self.assertEqual(location.volume_id(201, "vm-201-disk-0.qcow2"), "local:201/vm-201-disk-0.qcow2")

    def test_cifs_and_nfs_locations(self):
        ludus = storage.overlay_location("ludus")
        self.assertEqual(ludus.image_dir(201), Path("/mnt/pve/ludus/images/201"))
        self.assertEqual(ludus.volume_id(201, "vm-201-disk-0.qcow2"), "ludus:201/vm-201-disk-0.qcow2")
        self.assertEqual(storage.overlay_location("share").image_dir(7), Path("/mnt/pve/share/images/7"))
        self.assertEqual(storage.overlay_location("nfsvm").image_dir(7), Path("/mnt/pve/nfsvm/images/7"))

    def test_cifs_without_images_is_unsupported(self):
        rows = {info.name: info for info in storage.all_storage()}
        self.assertTrue(rows["ludus"].supported)
        self.assertTrue(rows["ludus"].snapshot_capable)
        self.assertTrue(rows["share"].supported)
        self.assertEqual(rows["cifsiso"].reason, "content does not include VM disk images")

    def test_validate_accepts_cifs_source_and_target(self):
        plan = self.plan()
        plan.storage = "ludus"
        with mock.patch.object(storage, "instant_available", return_value=True):
            storage.validate_plan_storage(plan, require_instant=True, source_storages={"ludus", "local"})

    def test_overlay_location_rejects_unsupported(self):
        with self.assertRaisesRegex(HostError, "type zfspool is not supported"):
            storage.overlay_location("tank")
        with self.assertRaisesRegex(HostError, "lvmthin.*cannot hold qcow2 overlay files"):
            storage.overlay_location("local-lvm")
        with self.assertRaisesRegex(HostError, "does not exist"):
            storage.overlay_location("missing")

    def plan(self):
        return ClonePlan(
            node="ludus",
            storage="local",
            targets=[CloneTarget(source_vmid=111, target_vmid=201, name="t1")],
        )

    def test_validate_checks_source_storages(self):
        with mock.patch.object(storage, "instant_available", return_value=True):
            storage.validate_plan_storage(self.plan(), require_instant=True, source_storages={"local"})
            with self.assertRaisesRegex(HostError, r"tank.*zfspool.*not supported"):
                storage.validate_plan_storage(
                    self.plan(), require_instant=True, source_storages={"tank"}
                )

    def test_validate_inactive_storage(self):
        plan = self.plan()
        plan.storage = "nopath"
        with self.assertRaisesRegex(HostError, "not active"):
            storage.validate_plan_storage(plan, require_instant=False)


if __name__ == "__main__":
    unittest.main()


class LvmThinBackendTests(unittest.TestCase):
    def setUp(self):
        for name, value in (("storage_config", CONFIGS), ("storage_status", STATUSES)):
            patcher = mock.patch.object(storage.proxmox, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.backend = storage.LvmThinBackend()
        self.cfg = CONFIGS[2]

    def pool(self, data, meta):
        return storage.lvm.LogicalVolume("pve", "data", "twi-aotz--", 0, "", data, meta)

    def test_lv_names_and_native_disk(self):
        self.assertEqual(self.backend.lv_name("local-lvm:vm-111-disk-0"), "vm-111-disk-0")
        self.assertEqual(self.backend.lv_name("local-lvm:base-100-disk-0/vm-111-disk-0"), "vm-111-disk-0")
        disk = self.backend.native_disk(self.cfg, "local-lvm", 201, 2)
        self.assertEqual((disk.volume, disk.path), ("local-lvm:vm-201-disk-2", "/dev/pve/vm-201-disk-2"))

    def test_provision_takes_thin_snapshot_of_origin(self):
        disk = self.backend.native_disk(self.cfg, "local-lvm", 201, 0)
        with mock.patch.object(storage.lvm, "thin_snapshot") as snap:
            self.backend.provision(disk, "local-lvm:vm-111-disk-0", 0)
        snap.assert_called_once_with("pve", "vm-111-disk-0", "vm-201-disk-0")

    def test_capacity_guard(self):
        with mock.patch.object(storage.lvm, "lv_info", return_value=self.pool(42.0, 10.0)):
            self.assertIsNone(self.backend.capacity_problem(self.cfg))
        with mock.patch.object(storage.lvm, "lv_info", return_value=self.pool(95.5, 10.0)):
            self.assertIn("data is 95.5% full", self.backend.capacity_problem(self.cfg))
        with mock.patch.object(storage.lvm, "lv_info", return_value=self.pool(10.0, 91.0)):
            self.assertIn("metadata is 91.0% full", self.backend.capacity_problem(self.cfg))
        with mock.patch.object(storage.lvm, "lv_info", return_value=None):
            self.assertIn("not found", self.backend.capacity_problem(self.cfg))

    def test_scratch_location_order(self):
        self.assertEqual(storage.scratch_location(None, "local-lvm").storage, "local")
        self.assertEqual(storage.scratch_location(None, "ludus").storage, "ludus")
        self.assertEqual(storage.scratch_location("ludus", "local-lvm").storage, "ludus")
        with self.assertRaisesRegex(HostError, "cannot hold qcow2 overlay files"):
            storage.scratch_location("local-lvm", "local-lvm")

    def test_validate_lvm_source_needs_scratch_and_capacity(self):
        plan = ClonePlan(
            node="ludus",
            storage="local-lvm",
            targets=[CloneTarget(source_vmid=111, target_vmid=201, name="t1")],
        )
        with mock.patch.object(storage, "instant_available", return_value=True), mock.patch.object(
            storage.lvm, "lv_info", return_value=self.pool(10.0, 10.0)
        ):
            storage.validate_plan_storage(plan, require_instant=True, source_storages={"local-lvm"})
            plan.scratch_storage = "backup"
            with self.assertRaisesRegex(HostError, "content does not include VM disk images"):
                storage.validate_plan_storage(plan, require_instant=True, source_storages={"local-lvm"})
        plan.scratch_storage = None
        with mock.patch.object(storage, "instant_available", return_value=True), mock.patch.object(
            storage.lvm, "lv_info", return_value=self.pool(99.0, 10.0)
        ):
            with self.assertRaisesRegex(HostError, "local-lvm.*99.0% full"):
                storage.validate_plan_storage(plan, require_instant=True, source_storages={"local-lvm"})


class LvmBackendTests(unittest.TestCase):
    def setUp(self):
        for name, value in (("storage_config", CONFIGS), ("storage_status", STATUSES)):
            patcher = mock.patch.object(storage.proxmox, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.backend = storage.LvmBackend()
        self.cfg = next(c for c in CONFIGS if c["storage"] == "vm-storage")

    def test_reasons(self):
        rows = {row.name: row for row in storage.all_storage()}
        self.assertTrue(rows["vm-storage"].supported)
        self.assertEqual(rows["novg"].reason, "has no vgname")
        self.assertFalse(self.backend.holds_overlay_files)
        self.assertEqual((self.backend.mirror_sync, self.backend.allocates), ("full", True))

    def test_provision_allocates_a_thick_lv(self):
        disk = self.backend.native_disk(self.cfg, "vm-storage", 201, 0)
        self.assertEqual((disk.volume, disk.path), ("vm-storage:vm-201-disk-0", "/dev/vms/vm-201-disk-0"))
        with mock.patch.object(storage.lvm, "create") as create:
            self.backend.provision(disk, "vm-storage:vm-111-disk-0", 34359738368)
        create.assert_called_once_with("vms", "vm-201-disk-0", 34359738368)

    def test_space_problem(self):
        with mock.patch.object(storage.lvm, "vg_free_bytes", return_value=100):
            self.assertIsNone(self.backend.space_problem(self.cfg, 100))
            self.assertIn("has 100 bytes free; the clone needs 101", self.backend.space_problem(self.cfg, 101))
        with mock.patch.object(storage.lvm, "vg_free_bytes", return_value=None):
            self.assertIn("volume group vms not found", self.backend.space_problem(self.cfg, 1))

    def test_lvm_source_needs_scratch(self):
        self.assertEqual(storage.scratch_location(None, "vm-storage").storage, "local")


class ContentDirsTests(unittest.TestCase):
    """``content-dirs`` moves VM disk images out of ``<path>/images``."""

    BACKENDS = (
        ("dir", storage.DirBackend(), {"storage": "local", "type": "dir", "path": "/var/lib/vz"}, "/var/lib/vz"),
        ("cifs", storage.NetworkFileBackend(), {"storage": "ludus", "type": "cifs"}, "/mnt/pve/ludus"),
    )

    def cfg(self, base, content_dirs=None):
        cfg = dict(base, content="images,iso")
        if content_dirs is not None:
            cfg["content-dirs"] = content_dirs
        return cfg

    def test_default_is_images(self):
        for kind, backend, base, root in self.BACKENDS:
            with self.subTest(kind):
                cfg = self.cfg(base)
                self.assertEqual(backend.overlay_dir(cfg, 800000), Path(root, "images", "800000"))
                self.assertIsNone(backend.unsupported_reason(cfg))

    def test_dict_and_string_forms(self):
        forms = (
            {"images": "vms", "iso": "iso"},
            "images=vms,iso=iso",
            " iso=iso , images=vms ",
        )
        for kind, backend, base, root in self.BACKENDS:
            for form in forms:
                with self.subTest(kind=kind, form=form):
                    cfg = self.cfg(base, form)
                    self.assertEqual(backend.overlay_dir(cfg, 800000), Path(root, "vms", "800000"))
                    self.assertIsNone(backend.unsupported_reason(cfg))

    def test_content_dirs_without_images_keeps_default(self):
        for kind, backend, base, root in self.BACKENDS:
            for form in ({"iso": "isos"}, "iso=isos", ""):
                with self.subTest(kind=kind, form=form):
                    cfg = self.cfg(base, form)
                    self.assertEqual(backend.overlay_dir(cfg, 7), Path(root, "images", "7"))

    def test_nested_subdir_is_allowed(self):
        for kind, backend, base, root in self.BACKENDS:
            with self.subTest(kind):
                cfg = self.cfg(base, "images=pve/vms")
                self.assertEqual(backend.overlay_dir(cfg, 7), Path(root, "pve", "vms", "7"))

    def test_unsafe_values_are_rejected(self):
        bad = ("/srv/vms", "..", "../vms", "vms/../../etc", "vm\\s", "")
        for kind, backend, base, _ in self.BACKENDS:
            for value in bad:
                for form in ({"images": value}, f"images={value}"):
                    with self.subTest(kind=kind, form=form):
                        cfg = self.cfg(base, form)
                        with self.assertRaisesRegex(HostError, "unsafe content-dirs images value"):
                            backend.overlay_dir(cfg, 7)
                        self.assertIn("unsafe content-dirs images value", backend.unsupported_reason(cfg))

    def test_unsafe_value_makes_storage_unusable(self):
        configs = [self.cfg(self.BACKENDS[1][2], {"images": "/etc"})]
        statuses = [{"name": "ludus", "status": "active"}]
        with mock.patch.object(storage.proxmox, "storage_config", return_value=configs), mock.patch.object(
            storage.proxmox, "storage_status", return_value=statuses
        ):
            with self.assertRaisesRegex(HostError, "cannot be used for a live clone: unsafe content-dirs"):
                storage.overlay_location("ludus")

    def test_overlay_path_matches_pvesm_path(self):
        location = storage.OverlayLocation(
            "ludus", storage.NetworkFileBackend(), self.cfg(self.BACKENDS[1][2], "images=vms")
        )
        expected = "/mnt/pve/ludus/vms/800000/vm-800000-disk-0.qcow2"
        with mock.patch.object(storage.proxmox, "volume_path", return_value=expected) as pvesm:
            self.assertEqual(location.overlay_path(800000, "vm-800000-disk-0.qcow2"), Path(expected))
        pvesm.assert_called_once_with("ludus:800000/vm-800000-disk-0.qcow2")

    def test_overlay_path_refuses_a_path_proxmox_would_not_find(self):
        location = storage.OverlayLocation("ludus", storage.NetworkFileBackend(), self.cfg(self.BACKENDS[1][2]))
        with mock.patch.object(
            storage.proxmox, "volume_path", return_value="/mnt/pve/ludus/vms/800000/vm-800000-disk-0.qcow2"
        ):
            with self.assertRaisesRegex(HostError, "Proxmox resolves ludus:800000/vm-800000-disk-0.qcow2 to"):
                location.overlay_path(800000, "vm-800000-disk-0.qcow2")
