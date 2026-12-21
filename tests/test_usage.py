"""k8s.usage(): the stats summary of the kubelet of a real node, Kubernetes 1.23 (beelink) and 1.37 (kind)."""

import json
import unittest
from pathlib import Path
from typing import Any

from _fake import SDKTestCase

from ktest_api import InvalidValue, KubeNotFound, NodeUsage
from ktest_api._inventory import Node as SiteNode

FIXTURES = Path(__file__).parent / "fixtures" / "k8s"


def summary(version: str) -> dict[str, Any]:
    return json.loads((FIXTURES / f"stats-summary-{version}.json").read_text())


class UsageTest(unittest.TestCase):
    def test_kubernetes_1_23(self) -> None:
        usage = NodeUsage.from_raw(summary("1.23"))
        self.assertEqual(usage.node, "beelink")
        self.assertAlmostEqual(usage.cpu_cores or 0, 0.557240149)
        self.assertEqual(usage.memory_bytes, 2425540608)
        self.assertEqual((usage.fs_used_bytes, usage.fs_capacity_bytes), (9320386560, 500277764096))
        # The kubelet of 1.23 on beelink has no default interface: only the list of interfaces.
        self.assertEqual([i.name for i in usage.interfaces], ["enp1s0", "enp2s0", "flannel.1", "cni0"])
        multus = usage.pods[0]
        self.assertEqual((multus.namespace, multus.name[:15]), ("kube-system", "kube-multus-ds-"))
        self.assertEqual([c.name for c in multus.containers], ["kube-multus"])
        self.assertIsNotNone(multus.containers[0].memory_bytes)
        self.assertIsNone(usage.raw)

    def test_kubernetes_1_37(self) -> None:
        usage = NodeUsage.from_raw(summary("1.37"))
        self.assertEqual(usage.node, "ktest-worker")
        self.assertEqual(len(usage.pods), 6)
        self.assertTrue(all(p.cpu_cores is not None for p in usage.pods))
        self.assertIn("eth0", [i.name for i in usage.interfaces])

    def test_missing_values_are_none(self) -> None:
        usage = NodeUsage.from_raw({"node": {"nodeName": "w1"}, "pods": [{"podRef": {"name": "p"}}]})
        self.assertEqual((usage.cpu_cores, usage.memory_bytes, usage.fs_used_bytes), (None, None, None))
        self.assertEqual((usage.interfaces, usage.pods[0].containers, usage.pods[0].cpu_cores), ([], [], None))


class UsageRequestTest(SDKTestCase):
    def test_the_node_name_goes_to_the_fixed_path(self) -> None:
        self.answer("node_list", [SiteNode("w1", "10.0.0.1", in_cluster=True)])
        self.answer("k8s_node_proxy", summary("1.37"))
        usage = self.t.k8s.usage(self.node_named("w1"))
        assert usage is not None
        self.assertEqual(self.calls[-1], ("k8s_node_proxy", {"node": "w1", "path": "proxy/stats/summary"}))

    def test_a_node_name_with_a_port_is_refused(self) -> None:
        for name in ("w1:10255", "w1:", "W1", "w1/x", "https:w1:10250"):
            with self.assertRaises(InvalidValue, msg=name):
                self.t.k8s.usage(name)
            with self.assertRaises(InvalidValue, msg=name):
                self.t.k8s.kubelet_config(name)
        self.assertNotIn("k8s_node_proxy", [m for m, _ in self.calls])

    def test_a_404_with_a_node_raises(self) -> None:
        self.answer("k8s_get", {"metadata": {"name": "w1"}})
        with self.assertRaises(KubeNotFound):
            self.t.k8s.usage("w1")


if __name__ == "__main__":
    unittest.main()
