"""Platforms against the fake nodes (fake/cluster.py), in this process."""

import _thread
import contextlib
import glob
import io
import os
import tempfile
import threading
import time
import unittest
from typing import override
from unittest import mock

from fake.cluster import Cluster

from ktest_api import Error, Kubernetes, Node, Nodes, Platform


def _host(hosts: Nodes, name: str) -> Node:
    node = hosts.get(name)
    assert node is not None, f"no node {name}"
    return node


def _node(p: Platform, name: str) -> Node:
    node = p.node(name)
    assert node is not None, f"no node {name}"
    return node


class PlatformTest(unittest.TestCase):
    maxDiff = None

    @override
    def setUp(self) -> None:
        self.cluster = Cluster(self.enterContext(tempfile.TemporaryDirectory()))
        self.addCleanup(self.cluster.close)
        self.enterContext(mock.patch.dict(os.environ, self.cluster.env()))
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.object(tempfile, "tempdir", self.tmp))

    def session(self) -> Platform:
        return Platform(**self.cluster.config())

    def test_quiet_and_no_files_left(self) -> None:
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr), self.session() as p:
            _node(p, "a").run("touch $KTEST_FAKE_NODE/marker")
        self.assertEqual((stdout.getvalue(), stderr.getvalue()), ("", ""))
        self.assertEqual(os.listdir(self.tmp), [])

    def test_close_undoes_nothing(self) -> None:
        with self.session() as p:
            _node(p, "a").run("touch $KTEST_FAKE_NODE/marker")
        self.assertTrue(self.cluster.node_file("a", "marker").exists())

    def test_ctrl_c_stops_the_call_and_its_command(self) -> None:
        with self.session() as p:
            threading.Timer(0.2, _thread.interrupt_main).start()  # as Ctrl-C: KeyboardInterrupt in the main thread
            start = time.monotonic()
            with self.assertRaises(KeyboardInterrupt):
                _node(p, "a").run("sleep 30; touch $KTEST_FAKE_NODE/done")
            self.assertLess(time.monotonic() - start, 10)
            time.sleep(0.5)
            self.assertFalse(self.cluster.node_file("a", "done").exists())  # the command was killed
            self.assertEqual(_node(p, "a").run("echo again").stdout, "again\n")  # later calls work

    def test_stderr_has_only_the_command_output(self) -> None:
        with self.session() as p:
            self.assertEqual(_node(p, "a").run("echo e >&2").stderr, "e\n")

    def test_each_failure_is_a_ktest_error(self) -> None:
        with self.session() as p, self.assertRaises(Error):
            _node(p, "a").run("exit 3")
        with self.assertRaisesRegex(Error, "no kubeconfig"):
            Kubernetes(str(self.cluster.root / "missing"))
        with self.assertRaisesRegex(Error, "no inventory"):
            Nodes(str(self.cluster.root / "missing.yaml"))

    def test_the_user_replaces_ansible_user(self) -> None:
        with Nodes(self.cluster.config()["inventory"]) as hosts:
            self.assertEqual([n.user for n in hosts], ["root", "root"])
        with Nodes(self.cluster.config()["inventory"], user="admin") as hosts:
            self.assertEqual([n.user for n in hosts], ["admin", "admin"])

    def test_shared_connections_are_optional(self) -> None:
        before = set(glob.glob(os.path.join(tempfile.gettempdir(), "ktest-api-*")))
        with Nodes(self.cluster.config()["inventory"]) as hosts:
            self.assertEqual(_host(hosts, "a").run("echo hi").stdout, "hi\n")
            self.assertEqual(set(glob.glob(os.path.join(tempfile.gettempdir(), "ktest-api-*"))), before)
        with Nodes(self.cluster.config()["inventory"], share_connections=True) as hosts:
            self.assertEqual(_host(hosts, "a").run("echo hi").stdout, "hi\n")
            self.assertEqual(len(set(glob.glob(os.path.join(tempfile.gettempdir(), "ktest-api-*"))) - before), 1)
        self.assertEqual(set(glob.glob(os.path.join(tempfile.gettempdir(), "ktest-api-*"))), before)

    def test_nodes_without_a_cluster(self) -> None:
        with Nodes(self.cluster.config()["inventory"]) as hosts:
            self.assertEqual(_host(hosts, "a").run("echo hi").stdout, "hi\n")

    def test_kubernetes_without_nodes(self) -> None:
        k8s = Kubernetes(self.cluster.config()["kubeconfig"])  # the fake API server has no nodes and no pods
        self.assertEqual((k8s.nodes(), k8s.pods()), ([], []))

    def test_two_platforms_at_once(self) -> None:
        with self.session() as one, self.session() as two:
            self.assertEqual(_node(one, "a").run("echo 1").stdout, "1\n")
            self.assertEqual(_node(two, "b").run("echo 2").stdout, "2\n")


if __name__ == "__main__":
    unittest.main()
