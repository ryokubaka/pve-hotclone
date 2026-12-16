import json
import unittest
from unittest import mock

from hotclone import lvm
from hotclone.errors import HostError


def lvs_output(**row):
    return json.dumps({"report": [{"lv": [row]}]})


class LvmTests(unittest.TestCase):
    def run_with(self, returncode=0, stdout=""):
        return mock.patch.object(
            lvm.proxmox, "run", return_value=mock.Mock(returncode=returncode, stdout=stdout, stderr="")
        )

    def test_lv_info_parses_pool_usage(self):
        out = lvs_output(
            vg_name="pve", lv_name="data", lv_attr="twi-aotz--", lv_size="1000",
            pool_lv="", data_percent="12.50", metadata_percent="",
        )
        with self.run_with(stdout=out) as run:
            info = lvm.lv_info("pve", "data")
        self.assertEqual(run.call_args.args[0][-1], "pve/data")
        self.assertEqual((info.size_bytes, info.data_percent, info.metadata_percent), (1000, 12.5, None))
        self.assertTrue(info.active)
        self.assertEqual(info.path, "/dev/pve/data")

    def test_lv_info_missing_and_garbage(self):
        with self.run_with(returncode=5):
            self.assertIsNone(lvm.lv_info("pve", "nope"))
        with self.run_with(stdout="not json"), self.assertRaisesRegex(HostError, "could not parse"):
            lvm.lv_info("pve", "data")

    def test_names_cannot_become_options_or_paths(self):
        for bad in ("-rf", "a/b", "..", "", "a b"):
            with self.assertRaises(HostError):
                lvm.check_name(bad, "logical volume")
        with mock.patch.object(lvm.proxmox, "run") as run, self.assertRaises(HostError):
            lvm.remove("pve", "--all")
        run.assert_not_called()

    def test_thin_snapshot_command(self):
        out = lvs_output(vg_name="pve", lv_name="vm-201-disk-0", lv_attr="Vwi-a-tz--", lv_size="1")
        with self.run_with(stdout=out) as run:
            lvm.thin_snapshot("pve", "vm-111-disk-0", "vm-201-disk-0")
        self.assertEqual(
            run.call_args_list[0].args[0],
            ["lvcreate", "--snapshot", "--name", "vm-201-disk-0", "--setactivationskip", "n",
             "--activate", "y", "pve/vm-111-disk-0"],
        )

    def test_thin_snapshot_must_exist_afterwards(self):
        with self.run_with(returncode=5), self.assertRaisesRegex(HostError, "did not create"):
            lvm.thin_snapshot("pve", "vm-111-disk-0", "vm-201-disk-0")

    def test_create_thick_lv(self):
        out = lvs_output(vg_name="vms", lv_name="vm-201-disk-0", lv_attr="-wi-a-----", lv_size="34363932672")
        with self.run_with(stdout=out) as run:
            lvm.create("vms", "vm-201-disk-0", 34359738368)
        self.assertEqual(
            run.call_args_list[0].args[0],
            ["lvcreate", "--name", "vm-201-disk-0", "--size", "34359738368b", "--activate", "y",
             "--wipesignatures", "y", "--yes", "vms"],
        )
        with self.assertRaisesRegex(HostError, "invalid size"):
            lvm.create("vms", "vm-201-disk-0", 0)

    def test_vg_free_bytes(self):
        out = json.dumps({"report": [{"vg": [{"vg_free": "1048576"}]}]})
        with self.run_with(stdout=out):
            self.assertEqual(lvm.vg_free_bytes("vms"), 1048576)
        with self.run_with(returncode=5):
            self.assertIsNone(lvm.vg_free_bytes("nope"))


if __name__ == "__main__":
    unittest.main()
