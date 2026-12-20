"""K8sNode reads the fields of a Node object the same way on each Kubernetes version since 1.23. The
fixtures are real Node objects from kind clusters (the images list and managedFields removed)."""

import json
import pathlib
import unittest

from ktest_api import K8sNode

FIXTURES = pathlib.Path(__file__).parent / "fixtures" / "node"


class K8sNodeTest(unittest.TestCase):
    def test_each_version_gives_the_same_fields(self) -> None:
        for version in ("v1.23", "v1.37"):
            with self.subTest(version=version):
                raw = json.loads((FIXTURES / f"{version}.json").read_text())
                status = K8sNode.from_raw(raw)
                self.assertTrue(status.name.endswith("-worker"))
                self.assertTrue(status.ready)
                self.assertEqual(status.conditions["Ready"], "True")
                self.assertEqual(status.conditions["MemoryPressure"], "False")
                self.assertFalse(status.unschedulable)
                self.assertTrue(status.boot_id)
                self.assertTrue(status.kubelet_version.startswith(version))
                self.assertEqual(status.allocatable["pods"], "110")
                self.assertIn("cpu", status.capacity)
                self.assertIs(status.raw, raw)
                self.assertTrue(status.internal_ip)
                self.assertIn(status.internal_ip, status.addresses)
                self.assertTrue(status.kernel_version)
                self.assertTrue(status.container_runtime.startswith("containerd://"))
                self.assertEqual(status.pod_cidrs, ["10.244.1.0/24"])

    def test_a_node_without_status_has_empty_values(self) -> None:
        status = K8sNode.from_raw({"metadata": {"name": "new"}})
        self.assertEqual((status.name, status.ready, status.boot_id), ("new", False, ""))
        self.assertEqual((status.conditions, status.capacity, status.allocatable), ({}, {}, {}))

    def test_a_cordoned_node(self) -> None:
        self.assertTrue(K8sNode.from_raw({"spec": {"unschedulable": True}}).unschedulable)


if __name__ == "__main__":
    unittest.main()
