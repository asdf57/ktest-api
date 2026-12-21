"""The bounds that the caller gives to the API server and to journalctl: list(limit=), pods(limit=),
nodes(limit=), events(limit=), logs(limit_bytes=) and journal.entries(limit=). The node or the API applies
them, so less data comes back."""

import os
import tempfile
import unittest
from typing import override
from unittest import mock

from fake.cluster import Cluster

from ktest_api import InvalidValue, Kubernetes, Limits, LogText, Platform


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
        calls = [path for _, path in self.cluster.api_calls() if "/log" in path]
        self.assertEqual(calls, ["/api/v1/namespaces/n/pods/p/log?tailLines=10&limitBytes=1025"])

    def test_a_continue_token_tells_truncated(self) -> None:
        self.cluster.api.pods = ["a", "b", "c"]
        cut = self.k8s.pods("n", limit=2)
        self.assertEqual(([p.name for p in cut], cut.truncated), (["a", "b"], True))
        self.assertFalse(self.k8s.pods("n", limit=3).truncated)
        self.assertFalse(self.k8s.pods("n").truncated)
        self.assertTrue(self.k8s.list("v1", "Pod", "n", limit=1).truncated)
        self.assertFalse(self.k8s.running_pods("n").truncated)
        self.assertEqual(
            Kubernetes(self.cluster.config()["kubeconfig"], limits=Limits(max_items=2)).pods("n").truncated, True
        )

    def test_one_byte_more_tells_a_cut_log(self) -> None:
        self.cluster.api.log = "0123456789"
        self.assertEqual(self.k8s.logs("n", "p", limit_bytes=4), LogText("0123", True))
        self.assertEqual(self.k8s.logs("n", "p", limit_bytes=10), LogText("0123456789", False))
        self.assertEqual(self.k8s.logs("n", "p"), LogText("0123456789", False))
        capped = Kubernetes(self.cluster.config()["kubeconfig"], limits=Limits(max_log_bytes=5))
        self.assertEqual(capped.logs("n", "p", limit_bytes=50), LogText("01234", True))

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
