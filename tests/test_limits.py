"""The Limits of a client: a read-only Kubernetes client, the kinds, the sizes and the file reads. A
refused call raises Refused before it sends anything."""

import os
import pathlib
import tempfile
import time
import unittest
from collections.abc import Callable
from typing import Any, override
from unittest import mock

from fake.cluster import Cluster

from ktest_api import Error, InvalidValue, Kubernetes, Limits, Node, Platform, Refused, WaitTimeout
from ktest_api._kube import refused_read_only
from ktest_api._proc import Deadline

READ_ONLY = Limits(read_only=True)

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
        return Kubernetes(self.cluster.config()["kubeconfig"], limits=READ_ONLY)

    def test_questions_work(self) -> None:
        k8s = self.k8s()
        self.assertEqual(k8s.pods("n"), [])
        self.assertEqual(k8s.list("v1", "Event", "n"), [])
        self.assertEqual({m for m, _ in self.cluster.api_calls()}, {"GET"})

    def test_each_action_raises_and_sends_nothing_that_changes(self) -> None:
        k8s = self.k8s()
        for name, call in ACTIONS.items():
            with self.subTest(name=name):
                with self.assertRaises(Refused) as caught:
                    call(k8s)
                self.assertIsInstance(caught.exception, Error)
                self.assertIn("the client is read-only (Limits.read_only)", str(caught.exception))
        self.assertEqual({m for m, _ in self.cluster.api_calls()} - {"GET"}, set())

    def test_a_write_reaches_the_api_without_read_only(self) -> None:
        k8s = Kubernetes(self.cluster.config()["kubeconfig"])
        k8s.delete("v1", "Pod", "x", "n")
        self.assertIn(("DELETE", "/api/v1/namespaces/n/pods/x"), self.cluster.api_calls())

    def test_the_platform_passes_read_only(self) -> None:
        with Platform(**self.cluster.config(), limits=READ_ONLY) as p, self.assertRaises(Refused):
            p.k8s.delete("v1", "Pod", "x", "n")
        with Platform(**self.cluster.config()) as p:
            p.k8s.delete("v1", "Pod", "x", "n")
        self.assertEqual(
            [c for c in self.cluster.api_calls() if c[0] != "GET"], [("DELETE", "/api/v1/namespaces/n/pods/x")]
        )


class KubernetesLimitsTest(unittest.TestCase):
    @override
    def setUp(self) -> None:
        self.cluster = Cluster(self.enterContext(tempfile.TemporaryDirectory()))
        self.addCleanup(self.cluster.close)

    def k8s(self, limits: Limits) -> Kubernetes:
        return Kubernetes(self.cluster.config()["kubeconfig"], limits=limits)

    def test_a_kind_outside_kinds_is_refused_before_any_request(self) -> None:
        k8s = self.k8s(Limits(kinds=frozenset({"Pod"})))
        for call in (
            lambda: k8s.get("v1", "Secret", "x", "n"),
            lambda: k8s.list("v1", "Secret", "n"),
            lambda: k8s.events("n"),
            k8s.nodes,
        ):
            with self.assertRaises(Refused) as caught:
                call()
            self.assertIn("the limits allow only the kinds Pod", str(caught.exception))
        self.assertEqual(self.cluster.api_calls(), [])
        self.assertEqual(k8s.pods("n"), [])

    def test_a_pod_log_is_of_the_kind_pod(self) -> None:
        with self.assertRaises(Refused):
            self.k8s(Limits(kinds=frozenset({"Node"}))).logs("n", "x")
        self.assertEqual(self.cluster.api_calls(), [])

    def test_the_platform_needs_the_kind_node(self) -> None:
        with self.assertRaises(Refused):
            Platform(**self.cluster.config(), limits=Limits(kinds=frozenset({"Pod"})))

    def test_max_items_is_the_limit_of_each_list(self) -> None:
        k8s = self.k8s(Limits(max_items=5))
        k8s.pods("n")
        k8s.pods("n", limit=3)
        k8s.pods("n", limit=50)
        k8s.events("n", limit=7)
        k8s.nodes()
        lists = [p for _, p in self.cluster.api_calls() if "?" in p]
        self.assertEqual(
            lists,
            [
                "/api/v1/namespaces/n/pods?limit=5",
                "/api/v1/namespaces/n/pods?limit=3",
                "/api/v1/namespaces/n/pods?limit=5",
                "/api/v1/namespaces/n/events?limit=5",
                "/api/v1/nodes?limit=5",
            ],
        )

    def test_no_max_items_sends_the_limit_of_the_caller(self) -> None:
        k8s = self.k8s(Limits())
        k8s.pods("n")
        k8s.pods("n", limit=50)
        self.assertEqual(
            [p for _, p in self.cluster.api_calls() if "pods" in p],
            ["/api/v1/namespaces/n/pods", "/api/v1/namespaces/n/pods?limit=50"],
        )

    def test_max_log_bytes_is_the_limit_of_a_log(self) -> None:
        k8s = self.k8s(Limits(max_log_bytes=100))
        k8s.logs("n", "x")
        k8s.logs("n", "x", limit_bytes=10)
        k8s.logs("n", "x", limit_bytes=1000)
        logs = [p for _, p in self.cluster.api_calls() if "/log" in p]
        self.assertEqual(
            logs,
            [
                "/api/v1/namespaces/n/pods/x/log?limitBytes=100",
                "/api/v1/namespaces/n/pods/x/log?limitBytes=10",
                "/api/v1/namespaces/n/pods/x/log?limitBytes=100",
            ],
        )

    def test_a_node_name_cannot_add_a_term_to_the_field_selector(self) -> None:
        k8s = self.k8s(Limits())
        k8s.pods("n", node="w1,metadata.name=x")
        k8s.events("n", object_name="a=b")
        paths = [p for _, p in self.cluster.api_calls() if "fieldSelector" in p]
        self.assertIn("fieldSelector=spec.nodeName%3Dw1%5C%2Cmetadata.name%5C%3Dx", paths[0])
        self.assertIn("fieldSelector=involvedObject.name%3Da%5C%3Db", paths[1])
        with self.assertRaises(InvalidValue):
            k8s.pods("n", node="a/b")


class LimitsValuesTest(unittest.TestCase):
    def test_wrong_values_are_refused(self) -> None:
        for bad in (
            lambda: Limits(max_items=0),
            lambda: Limits(max_file_bytes=-1),
            lambda: Limits(max_seconds=0),
            lambda: Limits(allowed_file_paths=("etc/*",)),
            lambda: Limits(allowed_file_paths=("*",)),
        ):
            with self.assertRaises(InvalidValue):
                bad()

    def test_file_refusal(self) -> None:
        limits = Limits(allowed_file_paths=("/etc/host*", "/etc/cni/*", "/proc/meminfo"))
        for path in ("/etc/hostname", "/etc/hosts", "/etc/cni/net.d/10.conflist", "/proc/meminfo"):
            self.assertIsNone(limits.file_refusal(path), path)
        for path in (
            "etc/hostname",
            "/etc/../root/x",
            "/etc//hostname",
            "//etc/hostname",
            "/etc/./hostname",
            "/etc",
            "/proc/meminfo2",
            "/proc/self/environ",
            "/etc/shadow",
            "/etc/HOSTS",
            "/etc/cni",
        ):
            self.assertIsNotNone(limits.file_refusal(path), path)
        self.assertIsNotNone(Limits(allowed_file_paths=()).file_refusal("/etc/hosts"))
        self.assertIsNone(Limits().file_refusal("/etc/hosts"))


class FileLimitsTest(unittest.TestCase):
    """node.file() with Limits. The fake ssh runs the commands on this machine, in a directory of the test."""

    @override
    def setUp(self) -> None:
        self.cluster = Cluster(self.enterContext(tempfile.TemporaryDirectory()))
        self.addCleanup(self.cluster.close)
        self.enterContext(mock.patch.dict(os.environ, self.cluster.env()))
        self.dir = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.outside = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (self.dir / "ok").write_text("hello")
        (self.dir / "big").write_text("x" * 100)
        (self.dir / "secret.txt").write_text("s")
        (self.outside / "x").write_text("outside")
        (self.dir / "link").symlink_to(self.outside / "x")
        os.mkfifo(self.dir / "fifo")

    def node(self, limits: Limits) -> Node:
        p = self.enterContext(Platform(**self.cluster.config(), limits=limits))
        node = p.node("a")
        assert node is not None
        return node

    def limits(self, max_file_bytes: int | None = 10) -> Limits:
        return Limits(
            allowed_file_paths=(
                f"{self.dir}/ok",
                f"{self.dir}/big",
                f"{self.dir}/fifo",
                f"{self.dir}/link",
                f"{self.dir}/n*",
            ),
            max_file_bytes=max_file_bytes,
        )

    def test_an_allowed_file(self) -> None:
        found = self.node(self.limits()).file(f"{self.dir}/ok")
        assert found is not None
        self.assertEqual((found.text, found.truncated), ("hello", False))

    def test_a_long_file_is_truncated(self) -> None:
        found = self.node(self.limits()).file(f"{self.dir}/big")
        assert found is not None
        self.assertEqual((found.text, found.truncated), ("x" * 10, True))

    def test_a_missing_file(self) -> None:
        self.assertIsNone(self.node(self.limits()).file(f"{self.dir}/nothing"))

    def test_refused_paths(self) -> None:
        node = self.node(self.limits())
        for path in (f"{self.outside}/x", f"{self.dir}/secret.txt", f"{self.dir}/../x", f"{self.dir}/link"):
            with self.assertRaises(Refused, msg=path):
                node.file(path)

    def test_a_symlink_to_a_refused_path_is_refused_after_realpath(self) -> None:
        with self.assertRaises(Refused) as caught:
            self.node(self.limits()).file(f"{self.dir}/link")
        self.assertIn(f"is {self.outside}/x", str(caught.exception))

    def test_a_blocking_read_ends_at_the_timeout(self) -> None:
        started = time.monotonic()
        with self.assertRaises(WaitTimeout):
            self.node(self.limits()).file(f"{self.dir}/fifo", timeout=1)
        self.assertLess(time.monotonic() - started, 10)

    def test_without_limits_the_file_is_read_whole(self) -> None:
        node = self.node(Limits())
        found = node.file(f"{self.dir}/link")
        assert found is not None
        self.assertEqual((found.text, found.truncated), ("outside", False))


class MaxSecondsTest(unittest.TestCase):
    @override
    def setUp(self) -> None:
        self.cluster = Cluster(self.enterContext(tempfile.TemporaryDirectory()))
        self.addCleanup(self.cluster.close)
        self.enterContext(mock.patch.dict(os.environ, self.cluster.env()))

    def test_a_node_command_with_timeout_60_under_max_seconds_1_uses_1(self) -> None:
        p = self.enterContext(Platform(**self.cluster.config(), limits=Limits(max_seconds=1)))
        node = p.node("a")
        assert node is not None
        started = time.monotonic()
        with self.assertRaises(WaitTimeout):
            node.run(["sleep", "10"], timeout=60)
        self.assertLess(time.monotonic() - started, 5)

    def test_the_deadline_of_a_request_is_capped(self) -> None:
        self.assertIsNone(Deadline().capped(None).remaining())
        self.assertLessEqual(Deadline(60).capped(1).remaining() or 0, 1)
        self.assertLessEqual(Deadline().capped(1).remaining() or 0, 1)
        self.assertLessEqual(Deadline(0.5).capped(10).remaining() or 0, 0.5)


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
