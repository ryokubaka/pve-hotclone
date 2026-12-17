import unittest
from unittest import mock

from hotclone import plan as plan_mod
from hotclone.errors import ValidationError

MAC_PATTERN = r"^([0-9A-F]{2}:){5}[0-9A-F]{2}$"


def valid_plan_dict():
    return {
        "version": 1,
        "node": "ludus",
        "atomic": True,
        "mode": "instant",
        "storage": "local",
        "targets": [
            {
                "source_vmid": 111,
                "target_vmid": 201,
                "name": "range2-DC01",
                "description": '{"groups": ["range2"]}',
                "net": [
                    {
                        "model": "virtio",
                        "bridge": "vmbr1002",
                        "tag": 10,
                        "mac": "BC:24:11:00:00:01",
                    }
                ],
            }
        ],
    }


class PlanValidationTests(unittest.TestCase):
    def test_round_trip(self):
        plan = plan_mod.ClonePlan.from_dict(valid_plan_dict())
        self.assertEqual(plan.targets[0].source_vmid, 111)
        self.assertEqual(plan.targets[0].net[0].bridge, "vmbr1002")
        self.assertEqual(plan_mod.ClonePlan.from_dict(plan.to_dict()).to_dict(), plan.to_dict())

    def test_scratch_storage(self):
        self.assertNotIn("scratch_storage", plan_mod.ClonePlan.from_dict(valid_plan_dict()).to_dict())
        data = dict(valid_plan_dict(), scratch_storage="ludus")
        plan = plan_mod.ClonePlan.from_dict(data)
        self.assertEqual(plan.scratch_storage, "ludus")
        self.assertEqual(plan.to_dict()["scratch_storage"], "ludus")
        with self.assertRaises(ValidationError):
            plan_mod.ClonePlan.from_dict(dict(valid_plan_dict(), scratch_storage="../etc"))

    def test_duplicate_target_vmid(self):
        data = valid_plan_dict()
        data["targets"].append(dict(data["targets"][0]))
        with self.assertRaises(ValidationError):
            plan_mod.ClonePlan.from_dict(data)

    def test_target_overlaps_source(self):
        data = valid_plan_dict()
        data["targets"][0]["target_vmid"] = 111
        with self.assertRaises(ValidationError):
            plan_mod.ClonePlan.from_dict(data)

    def test_invalid_name(self):
        data = valid_plan_dict()
        data["targets"][0]["name"] = "bad name"
        with self.assertRaises(ValidationError):
            plan_mod.ClonePlan.from_dict(data)

    def test_invalid_bridge(self):
        data = valid_plan_dict()
        data["targets"][0]["net"][0]["bridge"] = "bad bridge"
        with self.assertRaises(ValidationError):
            plan_mod.ClonePlan.from_dict(data)

    def test_invalid_tag(self):
        data = valid_plan_dict()
        data["targets"][0]["net"][0]["tag"] = 5000
        with self.assertRaises(ValidationError):
            plan_mod.ClonePlan.from_dict(data)

    def test_invalid_mac(self):
        data = valid_plan_dict()
        data["targets"][0]["net"][0]["mac"] = "not-a-mac"
        with self.assertRaises(ValidationError):
            plan_mod.ClonePlan.from_dict(data)

    def test_atomic_required(self):
        data = valid_plan_dict()
        data["atomic"] = False
        with self.assertRaises(ValidationError):
            plan_mod.ClonePlan.from_dict(data)

    def test_unknown_key(self):
        data = valid_plan_dict()
        data["targets"][0]["typo"] = True
        with self.assertRaises(ValidationError):
            plan_mod.ClonePlan.from_dict(data)


class BuildPlanTests(unittest.TestCase):
    def test_build_plan_uses_source_nics(self):
        config = {
            "name": "source-DC01",
            "description": '{"groups": ["source"]}',
            "net0": "virtio=BC:24:11:AA:BB:CC,bridge=vmbr1001,tag=10",
        }
        with mock.patch.object(plan_mod.proxmox, "vm_config", return_value=config):
            plan = plan_mod.build_plan(
                [111],
                [201],
                node="ludus",
                storage="local",
                mode="baseline",
                name_prefix="target-",
            )
        self.assertEqual(plan.targets[0].name, "target-source-DC01")
        self.assertEqual(plan.targets[0].net[0].bridge, "vmbr1001")
        self.assertEqual(plan.targets[0].net[0].tag, 10)
        self.assertNotEqual(plan.targets[0].net[0].mac, "BC:24:11:AA:BB:CC")
        self.assertRegex(plan.targets[0].net[0].mac or "", MAC_PATTERN)

    def test_build_plan_can_keep_source_macs(self):
        config = {
            "name": "source-DC01",
            "net0": "virtio=BC:24:11:AA:BB:CC,bridge=vmbr1001,tag=10",
        }
        with mock.patch.object(plan_mod.proxmox, "vm_config", return_value=config):
            plan = plan_mod.build_plan(
                [111],
                [201],
                node="ludus",
                storage="local",
                mode="baseline",
                keep_macs=True,
            )
        self.assertEqual(plan.targets[0].net[0].mac, "BC:24:11:AA:BB:CC")

    def test_build_plan_overrides_bridge_and_tag(self):
        config = {
            "name": "source-DC01",
            "net0": "virtio=BC:24:11:AA:BB:CC,bridge=vmbr1001,tag=10",
        }
        with mock.patch.object(plan_mod.proxmox, "vm_config", return_value=config):
            plan = plan_mod.build_plan(
                [111],
                [201],
                node="ludus",
                storage="local",
                mode="baseline",
                bridge="vmbr1002",
                tag=20,
            )
        self.assertEqual(plan.targets[0].net[0].bridge, "vmbr1002")
        self.assertEqual(plan.targets[0].net[0].tag, 20)
        self.assertRegex(plan.targets[0].net[0].mac or "", MAC_PATTERN)


    def test_build_plan_sets_pool(self):
        config = {
            "name": "source-DC01",
            "net0": "virtio=BC:24:11:AA:BB:CC,bridge=vmbr1001,tag=10",
        }
        with mock.patch.object(plan_mod.proxmox, "vm_config", return_value=config):
            plan = plan_mod.build_plan(
                [111],
                [201],
                node="ludus",
                storage="local",
                mode="instant",
                pool="hotclone-range2",
            )
        self.assertEqual(plan.targets[0].pool, "hotclone-range2")

    def test_invalid_pool(self):
        data = valid_plan_dict()
        data["targets"][0]["pool"] = "bad pool"
        with self.assertRaises(ValidationError):
            plan_mod.ClonePlan.from_dict(data)


if __name__ == "__main__":
    unittest.main()
