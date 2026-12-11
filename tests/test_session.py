"""Sessions (connect) against the fake nodes (fake/cluster.py), in this process."""

import contextlib
import io
import os
import tempfile
import unittest
from typing import override
from unittest import mock

from fake.cluster import Cluster

from ktest_api import KtestError, Session, connect, recover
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
        return connect(self.cluster.config(), yes=True)

    def test_quiet_undone_and_no_files_left(self) -> None:
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr), self.session() as p:
            p.node("a").run("touch $KTEST_FAKE_NODE/marker", undo="rm -f $KTEST_FAKE_NODE/marker")
            self.assertTrue(self.cluster.node_file("a", "marker").exists())
        self.assertEqual(p.left, 0)
        self.assertFalse(self.cluster.node_file("a", "marker").exists())
        self.assertEqual((stdout.getvalue(), stderr.getvalue()), ("", ""))
        self.assertEqual(os.listdir(self.tmp), [])

    def test_incomplete_cleanup_keeps_the_state_dir_for_recover(self) -> None:
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), self.session() as p:
            p.node("a").run("true", undo="test -e $KTEST_FAKE_NODE/fixed")
        self.assertEqual(p.left, 1)
        [state] = os.listdir(self.tmp)
        self.assertIn(f"ktest-api recover {os.path.join(self.tmp, state)}", stderr.getvalue())
        self.cluster.node_file("a", "fixed").touch()
        self.assertEqual(recover(os.path.join(self.tmp, state), io.StringIO()), 0)
        self.assertEqual(os.listdir(self.tmp), [])

    def test_stderr_has_only_the_command_output(self) -> None:
        with self.session() as p:
            self.assertEqual(p.node("a").run("echo e >&2").stderr, "e\n")

    def test_each_failure_is_a_ktest_error(self) -> None:
        with self.session() as p, self.assertRaises(KtestError):
            p.node("a").run("exit 3")
        with self.assertRaises(KtestError):
            connect(kubeconfig=str(self.cluster.root / "kubeconfig"), yes=True)

    def test_the_inventory_is_required(self) -> None:
        with self.assertRaisesRegex(SiteError, "inventory is required"):
            connect(kubeconfig=str(self.cluster.root / "kubeconfig"), yes=True)

    def test_the_user_replaces_ansible_user(self) -> None:
        self.assertEqual([n.user for n in make_site(self.cluster.config()).nodes], ["root", "root"])
        site = make_site({**self.cluster.config(), "user": "admin"})
        self.assertEqual([n.user for n in site.nodes], ["admin", "admin"])

    def test_a_site_object(self) -> None:
        site = Site(kubeconfig=str(self.cluster.root / "kubeconfig"),
                    discover=False,
                    nodes=[NodeSpec("a", address="a"), NodeSpec("b", address="b")])
        with connect(site=site, yes=True) as p:
            self.assertEqual([n.name for n in p.nodes], ["a", "b"])

    def test_one_session_at_a_time(self) -> None:
        with self.session():
            with self.assertRaises(RuntimeError):
                self.session()


if __name__ == "__main__":
    unittest.main()
