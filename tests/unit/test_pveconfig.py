import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from hotclone import locks, pveconfig
from hotclone.errors import HostError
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
        self.chown_patcher = mock.patch.object(pveconfig.os, "fchown")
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


class WriteTextTests(unittest.TestCase):
    def setUp(self):
        tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(tempdir.cleanup)
        self.dir = Path(tempdir.name)
        self.path = self.dir / "201.conf"
        self.tmp = self.dir / ".201.conf.hotclone.tmp"
        self.owners = []

        def fchown(fd, uid, gid):
            self.owners.append((uid, gid, stat.S_IMODE(os.fstat(fd).st_mode), os.fstat(fd).st_size))

        patcher = mock.patch.object(pveconfig.os, "fchown", side_effect=fchown)
        patcher.start()
        self.addCleanup(patcher.stop)

    def mode(self):
        return stat.S_IMODE(self.path.stat().st_mode)

    def test_new_config_is_root_www_data_0640(self):
        pveconfig._write_text(self.path, "name: t\n")
        self.assertEqual(self.path.read_text(encoding="utf-8"), "name: t\n")
        self.assertEqual(self.mode(), 0o640)
        uid, gid, mode_at_chown, size_at_chown = self.owners[0]
        self.assertEqual((uid, gid), (0, pveconfig.PVE_CONFIG_GID))
        self.assertEqual(mode_at_chown & 0o077, 0, "temp file is owner-only until its owner is set")
        self.assertEqual(size_at_chown, 0, "owner and mode are set before any content is written")
        self.assertFalse(self.tmp.exists())

    def test_existing_config_keeps_owner_and_mode(self):
        self.path.write_text("old\n", encoding="utf-8")
        os.chmod(self.path, 0o600)
        st = self.path.stat()
        pveconfig._write_text(self.path, "new\n")
        self.assertEqual(self.path.read_text(encoding="utf-8"), "new\n")
        self.assertEqual(self.mode(), 0o600)
        self.assertEqual(self.owners[0][:2], (st.st_uid, st.st_gid))

    def test_symlink_at_temp_path_is_not_followed(self):
        victim = self.dir / "victim"
        victim.write_text("keep\n", encoding="utf-8")
        self.tmp.symlink_to(victim)
        pveconfig._write_text(self.path, "name: t\n")
        self.assertEqual(victim.read_text(encoding="utf-8"), "keep\n")
        self.assertEqual(self.path.read_text(encoding="utf-8"), "name: t\n")
        self.assertFalse(self.tmp.is_symlink())

    def test_failure_removes_temp_file(self):
        with mock.patch.object(pveconfig.os, "replace", side_effect=OSError("read-only")):
            with self.assertRaisesRegex(HostError, "cannot write VM config"):
                pveconfig._write_text(self.path, "name: t\n")
        self.assertFalse(self.tmp.exists())
        self.assertFalse(self.path.exists())


if __name__ == "__main__":
    unittest.main()
