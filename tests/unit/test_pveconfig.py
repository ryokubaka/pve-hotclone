import tempfile
import unittest
from pathlib import Path
from unittest import mock

from hotclone import locks, pveconfig
from hotclone.plan import CloneTarget, NetOverride


SOURCE_CONFIG = """\
# managed by hand
agent: 1
name: source-DC01
ide2: none,media=cdrom
net0: virtio=BC:24:11:AA:BB:CC,bridge=vmbr1001,tag=10
parent: base-109-disk-0
smbios1: uuid=11111111-1111-1111-1111-111111111111
unused0: local:111/vm-111-disk-9.qcow2
virtio0: local:111/vm-111-disk-0.qcow2,discard=on,size=250G
vmgenid: 22222222-2222-2222-2222-222222222222

[PENDING]
virtio0: local:111/vm-111-disk-7.qcow2,discard=on,size=250G
"""


class TargetConfigTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.config_dir = Path(self.tempdir.name)
        self.patcher = mock.patch.object(pveconfig, "CONFIG_DIR", self.config_dir)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)
        self.chown_patcher = mock.patch.object(pveconfig.os, "chown")
        self.chown_patcher.start()
        self.addCleanup(self.chown_patcher.stop)
        self.lock_patcher = mock.patch.object(locks, "PVE_LOCK_DIR", self.config_dir / "lock")
        self.lock_patcher.start()
        self.addCleanup(self.lock_patcher.stop)
        (self.config_dir / "111.conf").write_text(SOURCE_CONFIG, encoding="utf-8")

    def test_target_config_preserves_non_volume_entries(self):
        target = CloneTarget(
            source_vmid=111,
            target_vmid=201,
            name="target-DC01",
            net=[NetOverride(model="virtio", bridge="vmbr1002", tag=20, mac="BC:24:11:00:00:01")],
        )
        config = pveconfig.build_target_config(
            111, target, {"virtio0": "local:201/vm-201-disk-0.qcow2"}
        )

        self.assertEqual(config["ide2"], "none,media=cdrom")
        self.assertEqual(config["name"], "target-DC01")
        self.assertEqual(config["virtio0"], "local:201/vm-201-disk-0.qcow2,discard=on,size=250G")
        self.assertEqual(config["net0"], "virtio=BC:24:11:00:00:01,bridge=vmbr1002,tag=20")
        self.assertNotIn("parent", config)
        self.assertNotIn("unused0", config)
        self.assertNotEqual(config["smbios1"], "uuid=11111111-1111-1111-1111-111111111111")
        self.assertNotEqual(config["vmgenid"], "22222222-2222-2222-2222-222222222222")

    def test_source_rewrite_keeps_comments_and_pending(self):
        pveconfig.rewrite_disk_volumes(
            111, {"virtio0": "local:111/vm-111-disk-0.hotclone-1.qcow2"}
        )
        text = (self.config_dir / "111.conf").read_text(encoding="utf-8")

        self.assertIn("# managed by hand", text)
        self.assertIn(
            "virtio0: local:111/vm-111-disk-0.hotclone-1.qcow2,discard=on,size=250G\n",
            text,
        )
        self.assertIn("[PENDING]", text)
        self.assertIn(
            "virtio0: local:111/vm-111-disk-7.qcow2,discard=on,size=250G",
            text,
        )

    def test_description_round_trip(self):
        description = '{ "groups": ["hcclone", "hcclone_router"] }'
        pveconfig.write_config(201, {"name": "target", "description": description})

        raw = (self.config_dir / "201.conf").read_text(encoding="utf-8")
        self.assertTrue(raw.startswith("#"))
        self.assertIn("%3A", raw)
        self.assertNotIn("description:", raw)
        self.assertEqual(pveconfig.read_description(201), description)

    def test_target_config_keeps_source_description(self):
        (self.config_dir / "111.conf").write_text(
            '#{ "groups"%3A ["source", "source_router"] }\nagent: 1\n',
            encoding="utf-8",
        )
        target = CloneTarget(source_vmid=111, target_vmid=201, name="target")
        config = pveconfig.build_target_config(111, target, {})

        self.assertEqual(config["description"], '{ "groups": ["source", "source_router"] }')


if __name__ == "__main__":
    unittest.main()
