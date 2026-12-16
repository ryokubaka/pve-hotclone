import unittest
from pathlib import Path
from unittest import mock

from hotclone import storage
from hotclone.errors import HostError
from hotclone.plan import ClonePlan, CloneTarget

CONFIGS = [
    {"storage": "local", "type": "dir", "path": "/var/lib/vz", "content": "iso,images,vztmpl"},
    {"storage": "backup", "type": "dir", "path": "/mnt/backup", "content": "backup"},
    {"storage": "local-lvm", "type": "lvmthin", "content": "images,rootdir"},
    {"storage": "nopath", "type": "dir", "content": "images"},
]
STATUSES = [
    {"name": "local", "status": "active"},
    {"name": "backup", "status": "active"},
    {"name": "local-lvm", "status": "active"},
    {"name": "nopath", "status": "inactive"},
]


class StorageBackendTests(unittest.TestCase):
    def setUp(self):
        for name, value in (("storage_config", CONFIGS), ("storage_status", STATUSES)):
            patcher = mock.patch.object(storage.proxmox, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_backend_registry(self):
        self.assertIsInstance(storage.backend_for("dir"), storage.DirBackend)
        self.assertIsNone(storage.backend_for("lvmthin"))
        self.assertEqual(storage.supported_types(), ["dir"])

    def test_reasons(self):
        rows = {info.name: info for info in storage.all_storage()}
        self.assertTrue(rows["local"].supported)
        self.assertIsNone(rows["local"].reason)
        self.assertEqual(rows["backup"].reason, "content does not include VM disk images")
        self.assertIn("type lvmthin is not supported", rows["local-lvm"].reason)
        self.assertEqual(rows["nopath"].reason, "has no path")
        self.assertIn("reason", rows["local"].to_dict())

    def test_overlay_location(self):
        location = storage.overlay_location("local")
        self.assertEqual(location.image_dir(201), Path("/var/lib/vz/images/201"))
        self.assertEqual(location.volume_id(201, "vm-201-disk-0.qcow2"), "local:201/vm-201-disk-0.qcow2")

    def test_overlay_location_rejects_unsupported(self):
        with self.assertRaisesRegex(HostError, "type lvmthin is not supported"):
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
            with self.assertRaisesRegex(HostError, r"local-lvm.*lvmthin.*not supported"):
                storage.validate_plan_storage(
                    self.plan(), require_instant=True, source_storages={"local-lvm"}
                )

    def test_validate_inactive_storage(self):
        plan = self.plan()
        plan.storage = "nopath"
        with self.assertRaisesRegex(HostError, "not active"):
            storage.validate_plan_storage(plan, require_instant=False)


if __name__ == "__main__":
    unittest.main()
