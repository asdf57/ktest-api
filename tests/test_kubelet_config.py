"""k8s.kubelet_config(): the configz of the kubelet of a real node, Kubernetes 1.23 (beelink) and 1.37 (kind)."""

import json
import unittest
from pathlib import Path
from typing import Any

from _fake import SDKTestCase

from ktest_api import KubeletConfig, KubeNotFound

FIXTURES = Path(__file__).parent / "fixtures" / "k8s"


def configz(version: str) -> dict[str, Any]:
    return json.loads((FIXTURES / f"configz-{version}.json").read_text())


class KubeletConfigTest(unittest.TestCase):
    def test_kubernetes_1_23(self) -> None:
        config = KubeletConfig.from_raw("beelink", configz("1.23"))
        self.assertEqual((config.node, config.cgroup_driver, config.max_pods), ("beelink", "systemd", 110))
        self.assertEqual(config.eviction_hard["memory.available"], "100Mi")
        self.assertEqual((config.cluster_dns, config.cluster_domain), (["172.29.0.10"], "cluster.local"))
        self.assertEqual((config.container_log_max_size, config.container_log_max_files), ("10Mi", 5))
        self.assertEqual((config.fail_swap_on, config.serialize_image_pulls), (True, True))
        self.assertEqual(config.enforce_node_allocatable, ["pods"])
        # Kubernetes 1.23 has no containerRuntimeEndpoint and no maxParallelImagePulls in the configuration.
        self.assertEqual((config.container_runtime_endpoint, config.max_parallel_image_pulls), ("", None))
        self.assertEqual((config.kube_reserved, config.feature_gates), ({}, {}))
        self.assertIsNone(config.raw)

    def test_kubernetes_1_37(self) -> None:
        config = KubeletConfig.from_raw("ktest-worker", configz("1.37"))
        self.assertEqual(config.container_runtime_endpoint, "unix:///run/containerd/containerd.sock")
        self.assertEqual((config.cgroup_root, config.fail_swap_on), ("/kubelet", False))
        self.assertEqual(
            config.eviction_hard, {"imagefs.available": "0%", "nodefs.available": "0%", "nodefs.inodesFree": "0%"}
        )

    def test_feature_gates_and_reserved(self) -> None:
        obj = {"kubeletconfig": {"featureGates": {"A": True, "B": False}, "systemReserved": {"cpu": "100m"}}}
        config = KubeletConfig.from_raw("w1", obj)
        self.assertEqual((config.feature_gates, config.system_reserved), ({"A": True, "B": False}, {"cpu": "100m"}))


class KubeletConfigRequestTest(SDKTestCase):
    def test_the_node_name_goes_to_the_fixed_path(self) -> None:
        self.answer("k8s_node_proxy", configz("1.37"))
        config = self.t.k8s.kubelet_config("w1")
        assert config is not None
        self.assertEqual(self.calls[-1], ("k8s_node_proxy", {"node": "w1", "path": "proxy/configz"}))

    def test_a_404_with_a_node_raises(self) -> None:
        self.answer("k8s_get", {"metadata": {"name": "w1"}})
        with self.assertRaises(KubeNotFound):
            self.t.k8s.kubelet_config("w1")


if __name__ == "__main__":
    unittest.main()
