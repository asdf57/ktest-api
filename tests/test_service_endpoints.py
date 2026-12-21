"""k8s.service_endpoints(): the Service kube-dns and its EndpointSlices of the lab cluster (Kubernetes 1.23)."""

import json
import unittest
from pathlib import Path
from typing import Any

from _fake import SDKTestCase

from ktest_api import Endpoint, EndpointPort, InvalidValue, ServiceEndpoints, ServicePort

FIXTURES = Path(__file__).parent / "fixtures" / "k8s"


def fixture(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text())


SERVICE = fixture("service-kube-dns-1.23.json")
SLICES = fixture("endpointslices-kube-dns-1.23.json")["items"]


class ServiceEndpointsTest(unittest.TestCase):
    def test_kube_dns_of_kubernetes_1_23(self) -> None:
        found = ServiceEndpoints.from_raw(SERVICE, SLICES)
        self.assertEqual((found.namespace, found.name, found.type), ("kube-system", "kube-dns", "ClusterIP"))
        self.assertEqual(found.cluster_ip, "172.29.0.10")
        self.assertEqual(found.ports[0], ServicePort("dns", "UDP", 53, "53", None))
        self.assertEqual(found.selector, {"k8s-app": "kube-dns"})
        self.assertEqual([e.ip for e in found.endpoints], ["172.28.0.2", "172.28.0.3"])
        first = found.endpoints[0]
        self.assertEqual((first.ready, first.serving, first.terminating, first.node), (True, True, False, "zima"))
        self.assertTrue(first.pod.startswith("coredns-"))
        self.assertIn(EndpointPort("dns", "UDP", 53), first.ports)

    def test_the_conditions_follow_the_api(self) -> None:
        slices = [
            {
                "metadata": {"name": "s"},
                "ports": [{"name": "a"}],
                "endpoints": [
                    {"addresses": ["10.0.0.1", "10.0.0.2"]},  # no conditions: ready and serving
                    {"addresses": ["10.0.0.3"], "conditions": {"ready": False, "terminating": True}},
                    {"addresses": ["10.0.0.4"], "conditions": {"ready": False, "serving": True}},
                    {"addresses": ["10.0.0.5"], "targetRef": {"kind": "Node", "name": "w1"}},
                ],
            }
        ]
        found = ServiceEndpoints.from_raw({"metadata": {"name": "a"}, "spec": {"clusterIP": "None"}}, slices)
        self.assertEqual(
            found.endpoints[:3],
            [
                Endpoint("10.0.0.1", True, True, False, "", "", [EndpointPort("a", "", None)]),
                Endpoint("10.0.0.2", True, True, False, "", "", [EndpointPort("a", "", None)]),
                Endpoint("10.0.0.3", False, False, True, "", "", [EndpointPort("a", "", None)]),
            ],
        )
        self.assertEqual((found.endpoints[3].serving, found.endpoints[4].pod), (True, ""))
        self.assertEqual((found.cluster_ip, found.ports, found.selector), ("None", [], {}))


class ServiceEndpointsRequestTest(SDKTestCase):
    def test_the_slices_of_the_service_by_their_label(self) -> None:
        self.answer("k8s_get", SERVICE)
        self.answer("k8s_list", SLICES)
        found = self.t.k8s.service_endpoints("kube-system", "kube-dns")
        assert found is not None
        self.assertEqual(len(found.endpoints), 2)
        params = dict(self.calls)["k8s_list"]
        self.assertEqual((params["api_version"], params["kind"]), ("discovery.k8s.io/v1", "EndpointSlice"))
        self.assertEqual(params["label_selector"], "kubernetes.io/service-name=kube-dns")

    def test_a_name_cannot_add_a_term_to_the_selector(self) -> None:
        for name in ("a,b", "a=b", "A", "-a", "a" * 64):
            with self.subTest(name=name), self.assertRaises(InvalidValue):
                self.t.k8s.service_endpoints("n", name)
        self.assertEqual([m for m in self.methods() if m != "node_list"], [])


if __name__ == "__main__":
    unittest.main()
