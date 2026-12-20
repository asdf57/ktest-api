"""The bounds that the caller gives to the API server and to journalctl: list(limit=), pods(limit=),
nodes(limit=), events(limit=), logs(limit_bytes=) and journal.entries(limit=). The node or the API applies
them, so less data comes back."""

import os
import tempfile
import unittest
from typing import override
from unittest import mock

from fake.cluster import Cluster

from ktest_api import InvalidValue, Kubernetes, Platform


class BoundsTest(unittest.TestCase):
    @override
    def setUp(self) -> None:
        self.cluster = Cluster(self.enterContext(tempfile.TemporaryDirectory()))
        self.addCleanup(self.cluster.close)
        self.enterContext(mock.patch.dict(os.environ, self.cluster.env()))
        self.k8s = Kubernetes(self.cluster.config()["kubeconfig"])

    def test_list_sends_the_limit(self) -> None:
        self.k8s.list("v1", "Pod", "n", limit=5)
        self.k8s.list("v1", "Pod", "n")
        calls = [path for _, path in self.cluster.api_calls() if "/pods" in path]
        self.assertEqual(calls, ["/api/v1/namespaces/n/pods?limit=5", "/api/v1/namespaces/n/pods"])

    def test_pods_nodes_and_events_send_the_limit(self) -> None:
        self.k8s.pods("n", limit=2)
        self.k8s.nodes(limit=3)
        self.k8s.events("n", limit=4)
        calls = [path for _, path in self.cluster.api_calls() if "limit=" in path]
        self.assertEqual(
            calls,
            ["/api/v1/namespaces/n/pods?limit=2", "/api/v1/nodes?limit=3", "/api/v1/namespaces/n/events?limit=4"],
        )

    def test_logs_sends_limit_bytes(self) -> None:
        self.k8s.logs("n", "p", tail=10, limit_bytes=1024)
        calls = [path for _, path in self.cluster.api_calls() if path.endswith(("log", "1024"))]
        self.assertEqual(calls, ["/api/v1/namespaces/n/pods/p/log?tailLines=10&limitBytes=1024"])

    def test_a_limit_less_than_1_is_refused(self) -> None:
        with self.assertRaises(InvalidValue):
            self.k8s.list("v1", "Pod", "n", limit=0)
        with self.assertRaises(InvalidValue):
            self.k8s.logs("n", "p", limit_bytes=0)
        with self.assertRaises(InvalidValue):
            self.k8s.pods(limit=0)
        with self.assertRaises(InvalidValue):
            self.k8s.nodes(limit=0)
        with self.assertRaises(InvalidValue):
            self.k8s.events(limit=-1)
        with Platform(**self.cluster.config()) as p:
            node = p.node("a")
            assert node is not None
            with self.assertRaises(InvalidValue):
                node.journal.entries(limit=0)
        self.assertNotIn("/pods", " ".join(path for _, path in self.cluster.api_calls()))


if __name__ == "__main__":
    unittest.main()
