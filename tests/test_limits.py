"""A read-only Kubernetes client: questions work, and each action raises ReadOnlyError before it sends
anything."""

import os
import tempfile
import unittest
from collections.abc import Callable
from typing import Any, override
from unittest import mock

from fake.cluster import Cluster

from ktest_api import Error, Kubernetes, Platform, ReadOnlyError
from ktest_api._kube import refused_read_only

# Each action of Kubernetes, with arguments.
ACTIONS: dict[str, Callable[[Kubernetes], Any]] = {
    "apply": lambda k: k.apply({"apiVersion": "v1", "kind": "Pod", "metadata": {"name": "x", "namespace": "n"}}),
    "namespace": lambda k: k.namespace("n"),
    "label": lambda k: k.label("v1", "Pod", "x", {"a": "b"}, namespace="n"),
    "annotate": lambda k: k.annotate("v1", "Pod", "x", {"a": "b"}, namespace="n"),
    "patch": lambda k: k.patch("v1", "Pod", "x", {"a": 1}, namespace="n"),
    "delete": lambda k: k.delete("v1", "Pod", "x", "n"),
    "scale": lambda k: k.scale("Deployment", "x", "n", 1),
    "rollout_restart": lambda k: k.rollout_restart("Deployment", "x", "n"),
    "cordon": lambda k: k.cordon("w1"),
    "uncordon": lambda k: k.uncordon("w1"),
}


class ReadOnlyTest(unittest.TestCase):
    @override
    def setUp(self) -> None:
        self.cluster = Cluster(self.enterContext(tempfile.TemporaryDirectory()))
        self.addCleanup(self.cluster.close)
        self.enterContext(mock.patch.dict(os.environ, self.cluster.env()))

    def k8s(self) -> Kubernetes:
        return Kubernetes(self.cluster.config()["kubeconfig"], read_only=True)

    def test_questions_work(self) -> None:
        k8s = self.k8s()
        self.assertEqual(k8s.pods("n"), [])
        self.assertEqual(k8s.list("v1", "Event", "n"), [])
        self.assertEqual({m for m, _ in self.cluster.api_calls()}, {"GET"})

    def test_each_action_raises_and_sends_nothing_that_changes(self) -> None:
        k8s = self.k8s()
        for name, call in ACTIONS.items():
            with self.subTest(name=name):
                with self.assertRaises(ReadOnlyError) as caught:
                    call(k8s)
                self.assertIsInstance(caught.exception, Error)
                self.assertIn("the client is read-only (read_only=True)", str(caught.exception))
        self.assertEqual({m for m, _ in self.cluster.api_calls()} - {"GET"}, set())

    def test_a_write_reaches_the_api_without_read_only(self) -> None:
        k8s = Kubernetes(self.cluster.config()["kubeconfig"])
        k8s.delete("v1", "Pod", "x", "n")
        self.assertIn(("DELETE", "/api/v1/namespaces/n/pods/x"), self.cluster.api_calls())

    def test_the_platform_passes_read_only(self) -> None:
        with Platform(**self.cluster.config(), read_only=True) as p, self.assertRaises(ReadOnlyError):
            p.k8s.delete("v1", "Pod", "x", "n")
        with Platform(**self.cluster.config()) as p:
            p.k8s.delete("v1", "Pod", "x", "n")
        self.assertEqual(
            [c for c in self.cluster.api_calls() if c[0] != "GET"], [("DELETE", "/api/v1/namespaces/n/pods/x")]
        )


class RefusedPathsTest(unittest.TestCase):
    def test_writes_and_stream_subresources_are_refused(self) -> None:
        for method, path in (
            ("POST", "/api/v1/namespaces/n/pods"),
            ("PUT", "/api/v1/namespaces/n/pods/x"),
            ("PATCH", "/api/v1/nodes/w1"),
            ("DELETE", "/apis/apps/v1/namespaces/n/deployments/x"),
            ("GET", "/api/v1/namespaces/n/pods/x/exec"),
            ("GET", "/api/v1/namespaces/n/pods/x/attach"),
            ("GET", "/api/v1/namespaces/n/pods/x/portforward"),
            ("GET", "/api/v1/namespaces/n/services/x/proxy"),
            ("GET", "/api/v1/namespaces/n/services/x/proxy/metrics"),
            ("GET", "/api/v1/nodes/w1/proxy/stats/summary"),
            ("GET", "/api/v1/proxy/nodes/w1/"),
        ):
            self.assertTrue(refused_read_only(method, path), f"{method} {path}")

    def test_reads_pass(self) -> None:
        for path in (
            "/version",
            "/api/v1",
            "/apis/apps/v1",
            "/api/v1/nodes",
            "/api/v1/nodes/proxy",
            "/api/v1/namespaces/proxy",
            "/api/v1/namespaces/proxy/pods",
            "/api/v1/namespaces/n/pods/exec",
            "/api/v1/namespaces/n/pods/x/log",
            "/apis/apps/v1/namespaces/n/deployments/x/status",
        ):
            self.assertFalse(refused_read_only("GET", path), path)


if __name__ == "__main__":
    unittest.main()
