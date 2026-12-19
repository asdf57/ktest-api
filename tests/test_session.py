"""Sessions against the fake nodes (fake/cluster.py), in this process."""

import contextlib
import io
import os
import tempfile
import time
import threading
import unittest
from typing import override
from unittest import mock

from fake.cluster import Cluster

from ktest_api import Cancelled, KtestError, Session
from ktest_api.session import make_site
from ktest_api.engine.site import NodeSpec, Site, SiteError


class SessionTest(unittest.TestCase):
    maxDiff = None

    @override
    def setUp(self) -> None:
        self.cluster = Cluster(self.enterContext(tempfile.TemporaryDirectory()))
        self.addCleanup(self.cluster.close)
        self.enterContext(mock.patch.dict(os.environ, self.cluster.env()))
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.object(tempfile, "tempdir", self.tmp))

    def session(self) -> Session:
        return Session(**self.cluster.config())

    def test_quiet_and_no_files_left(self) -> None:
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr), self.session() as p:
            p.node("a").run("touch $KTEST_FAKE_NODE/marker")
        self.assertEqual((stdout.getvalue(), stderr.getvalue()), ("", ""))
        self.assertEqual(os.listdir(self.tmp), [])

    def test_close_undoes_nothing(self) -> None:
        with self.session() as p:
            p.node("a").run("touch $KTEST_FAKE_NODE/marker")
        self.assertTrue(self.cluster.node_file("a", "marker").exists())

    def test_interrupt_lets_the_call_finish_then_raises_one_time(self) -> None:
        with self.session() as p:
            threading.Timer(0.2, p.interrupt).start()
            with self.assertRaises(Cancelled):
                p.node("a").run("sleep 1; touch $KTEST_FAKE_NODE/done")
            self.assertTrue(self.cluster.node_file("a", "done").exists())  # the call ran to completion
            self.assertEqual(p.node("a").run("echo again").stdout, "again\n")  # later calls work

    def test_cancel_ends_the_call_and_each_later_call(self) -> None:
        with self.session() as p:
            threading.Timer(0.2, p.cancel).start()
            start = time.monotonic()
            with self.assertRaises(Cancelled):
                p.node("a").run("sleep 30; touch $KTEST_FAKE_NODE/done")
            self.assertLess(time.monotonic() - start, 10)
            self.assertFalse(self.cluster.node_file("a", "done").exists())
            with self.assertRaises(Cancelled):
                p.node("a").run("true")

    def test_stderr_has_only_the_command_output(self) -> None:
        with self.session() as p:
            self.assertEqual(p.node("a").run("echo e >&2").stderr, "e\n")

    def test_each_failure_is_a_ktest_error(self) -> None:
        with self.session() as p, self.assertRaises(KtestError):
            p.node("a").run("exit 3")
        with self.assertRaises(KtestError):
            Session(kubeconfig=str(self.cluster.root / "kubeconfig"))

    def test_the_inventory_is_required(self) -> None:
        with self.assertRaisesRegex(SiteError, "inventory is required"):
            Session(kubeconfig=str(self.cluster.root / "kubeconfig"))

    def test_the_user_replaces_ansible_user(self) -> None:
        self.assertEqual([n.user for n in make_site(**self.cluster.config()).nodes], ["root", "root"])
        site = make_site(**self.cluster.config(), user="admin")
        self.assertEqual([n.user for n in site.nodes], ["admin", "admin"])

    def test_the_context_selects_a_kubeconfig_context(self) -> None:
        self.assertEqual(make_site(**self.cluster.config()).kube_context, "")
        self.assertEqual(make_site(**self.cluster.config(), context="readonly").kube_context, "readonly")

    def test_a_site_object(self) -> None:
        site = Site(
            kubeconfig=str(self.cluster.root / "kubeconfig"),
            discover=False,
            nodes=[NodeSpec("a", address="a"), NodeSpec("b", address="b")],
        )
        with Session(site=site) as p:
            self.assertEqual([n.name for n in p.nodes], ["a", "b"])

    def test_the_log_goes_to_the_logging_module(self) -> None:
        with self.session() as p, self.assertLogs("ktest_api", "INFO") as logs:
            p.shell("echo hello", stream=True)
        self.assertIn("shell| hello", [r.getMessage() for r in logs.records])

    def test_one_session_at_a_time(self) -> None:
        with self.session():
            with self.assertRaises(RuntimeError):
                self.session()


if __name__ == "__main__":
    unittest.main()
