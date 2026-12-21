"""The settings of the constructors: the keyword, else the KTEST_ environment variable. ktest-api reads
no other variable: not KUBECONFIG, not ~/.kube/config."""

import os
import tempfile
import unittest
from typing import override
from unittest import mock

from fake.cluster import Cluster

from ktest_api import InvalidValue, Kubernetes, Nodes, NotFound, Platform

SETTINGS = ("KTEST_INVENTORY", "KTEST_SSH_KEY", "KTEST_KUBECONFIG", "KUBECONFIG")


def identity(nodes: Nodes) -> str:
    """The key file that ssh gets with -i ("" for none)."""
    return nodes._ssh.identity  # noqa: SLF001  # the test reads the SSH settings


class SettingsTest(unittest.TestCase):
    @override
    def setUp(self) -> None:
        self.cluster = Cluster(self.enterContext(tempfile.TemporaryDirectory()))
        self.addCleanup(self.cluster.close)
        env = {k: v for k, v in os.environ.items() if k not in SETTINGS} | self.cluster.env()
        self.enterContext(mock.patch.dict(os.environ, env, clear=True))
        self.kubeconfig = self.cluster.config()["kubeconfig"]
        self.inventory = self.cluster.config()["inventory"]

    def test_kubeconfig(self) -> None:
        with self.assertRaisesRegex(InvalidValue, "no kubeconfig: pass kubeconfig= or set KTEST_KUBECONFIG"):
            Kubernetes()
        with mock.patch.dict(os.environ, {"KUBECONFIG": self.kubeconfig}), self.assertRaises(InvalidValue):
            Kubernetes()  # KUBECONFIG is not a setting of ktest-api
        with mock.patch.dict(os.environ, {"KTEST_KUBECONFIG": self.kubeconfig}):
            self.assertTrue(Kubernetes().host.startswith("http://127.0.0.1:"))
        with mock.patch.dict(os.environ, {"KTEST_KUBECONFIG": "/nonexistent/kubeconfig"}):
            self.assertTrue(Kubernetes(self.kubeconfig).host)  # the keyword comes first
            with self.assertRaisesRegex(NotFound, "no kubeconfig at /nonexistent/kubeconfig"):
                Kubernetes()

    def test_inventory_and_ssh_key(self) -> None:
        with self.assertRaisesRegex(InvalidValue, "no inventory: pass inventory= or set KTEST_INVENTORY"):
            Nodes()
        with mock.patch.dict(os.environ, {"KTEST_INVENTORY": self.inventory}):
            self.assertEqual([n.name for n in Nodes()], ["a", "b"])
            self.assertEqual(identity(Nodes()), "")  # no key: ssh uses its own defaults
        with mock.patch.dict(os.environ, {"KTEST_INVENTORY": "/nonexistent/hosts.yaml", "KTEST_SSH_KEY": "/k/env"}):
            nodes = Nodes(self.inventory)  # the keyword comes first
            self.assertEqual(identity(nodes), "/k/env")
            self.assertEqual(identity(Nodes(self.inventory, ssh_key="/k/arg")), "/k/arg")

    def test_platform(self) -> None:
        with self.assertRaisesRegex(InvalidValue, "no inventory"):
            Platform(kubeconfig=self.kubeconfig)
        with self.assertRaisesRegex(InvalidValue, "no kubeconfig"):
            Platform(inventory=self.inventory)
        env = {"KTEST_INVENTORY": self.inventory, "KTEST_KUBECONFIG": self.kubeconfig, "KTEST_SSH_KEY": "/k/env"}
        with mock.patch.dict(os.environ, env), Platform() as p:
            self.assertEqual([n.name for n in p.nodes], ["a", "b"])
            self.assertEqual(identity(p.nodes), "/k/env")


if __name__ == "__main__":
    unittest.main()
