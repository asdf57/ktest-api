"""K8sNode reads the fields of a Node object the same way on each Kubernetes version since 1.23. The
fixtures are real Node objects from kind clusters (the images list and managedFields removed)."""

import json
import pathlib
import unittest

from ktest_api import Event, JSONError, K8sNode, Pod, Workload

FIXTURES = pathlib.Path(__file__).parent / "fixtures" / "node"


class K8sNodeTest(unittest.TestCase):
    def test_each_version_gives_the_same_fields(self) -> None:
        for version in ("v1.23", "v1.37"):
            with self.subTest(version=version):
                raw = json.loads((FIXTURES / f"{version}.json").read_text())
                status = K8sNode.from_raw(raw, raw=True)
                self.assertTrue(status.name.endswith("-worker"))
                self.assertTrue(status.ready)
                self.assertEqual(status.conditions["Ready"].status, "True")
                self.assertEqual(status.conditions["Ready"].reason, "KubeletReady")
                self.assertTrue(status.conditions["Ready"].last_transition_time)
                self.assertEqual(status.conditions["MemoryPressure"].status, "False")
                self.assertTrue(status.os_image)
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
        self.assertEqual(status.os_image, "")

    def test_a_cordoned_node(self) -> None:
        self.assertTrue(K8sNode.from_raw({"metadata": {"name": "w1"}, "spec": {"unschedulable": True}}).unschedulable)


class WrongTypeTest(unittest.TestCase):
    """A field of a wrong type raises JSONError with the name of the object and the field."""

    def test_a_field_of_a_wrong_type_raises_json_error(self) -> None:
        meta = {"name": "a", "namespace": "n"}
        cases = [
            (
                K8sNode.from_raw,
                {"metadata": {"name": "w1"}, "status": {"conditions": ["Ready"]}},
                "Node w1",
                "conditions",
            ),
            (K8sNode.from_raw, {"metadata": {"name": "w1"}, "spec": {"taints": "x"}}, "Node w1", "spec.taints"),
            (K8sNode.from_raw, {"metadata": {"name": "w1", "labels": ["a"]}}, "Node w1", "metadata.labels"),
            (K8sNode.from_raw, {"metadata": "w1"}, "Node", "metadata"),
            (K8sNode.from_raw, ["not an object"], "Node", "not a JSON object"),
            (
                Pod.from_raw,
                {"metadata": meta, "status": {"containerStatuses": [{"restartCount": "x"}]}},
                "Pod n/a",
                "restartCount",
            ),
            (Pod.from_raw, {"metadata": meta, "status": {"podIPs": [1]}}, "Pod n/a", "podIPs"),
            (
                Workload.from_raw,
                {"kind": "Deployment", "metadata": meta, "spec": {"replicas": "x"}},
                "Deployment n/a",
                "spec.replicas",
            ),
            (
                Workload.from_raw,
                {"kind": "DaemonSet", "metadata": meta, "status": {"numberReady": [1]}},
                "DaemonSet n/a",
                "status.numberReady",
            ),
            (Event.from_raw, {"metadata": meta, "count": "many"}, "Event n/a", "count"),
            (Event.from_raw, {"metadata": meta, "involvedObject": "pod"}, "Event n/a", "involvedObject"),
        ]
        for parse, raw, name, field in cases:
            with self.subTest(raw=raw):
                with self.assertRaises(JSONError) as caught:
                    parse(raw)  # ty: ignore[invalid-argument-type]  # a wrong object on purpose
                self.assertIn(name, str(caught.exception))
                self.assertIn(field, str(caught.exception))


if __name__ == "__main__":
    unittest.main()
