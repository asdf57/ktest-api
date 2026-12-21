"""Platforms against the fake nodes (fake/cluster.py), in this process."""

import _thread
import contextlib
import glob
import io
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections.abc import Callable
from typing import override
from unittest import mock

from fake.cluster import Cluster

from ktest_api import Error, Kubernetes, Node, Nodes, Platform, SharedConnectionConfig, _ssh

SLEEP = "import time; print('ready', flush=True); time.sleep(60)"
IGNORE_TERM = (
    "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print('ready', flush=True); time.sleep(60)"
)


def _started(argv: list[str]) -> subprocess.Popen[str]:
    """Start a test process and wait until it prints "ready": then its command line and its signal
    handler are in place, and close() sees it at its first scan."""
    proc = subprocess.Popen(argv, stdout=subprocess.PIPE, text=True)
    assert proc.stdout is not None
    if proc.stdout.readline() != "ready\n":
        raise AssertionError(f"the test process {argv} did not start")
    return proc


def _slow(scan: Callable[[str], list[int]], text: str) -> list[int]:
    """A scan of /proc that takes longer than MASTER_STOP, as on a loaded host."""
    time.sleep(_ssh.MASTER_STOP + 0.1)
    return scan(text)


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
        with Nodes(self.cluster.config()["inventory"], share_connections=SharedConnectionConfig()) as hosts:
            self.assertEqual(_host(hosts, "a").run("echo hi").stdout, "hi\n")
            self.assertEqual(len(set(glob.glob(os.path.join(tempfile.gettempdir(), "ktest-api-*"))) - before), 1)
        self.assertEqual(set(glob.glob(os.path.join(tempfile.gettempdir(), "ktest-api-*"))), before)

    def test_a_preconnect_starts_each_master_in_the_constructor(self) -> None:
        inventory = self.cluster.config()["inventory"]
        with mock.patch.object(_ssh.Client, "_ensure_master") as start:
            with Nodes(inventory, share_connections=SharedConnectionConfig()):
                self.assertEqual(start.call_count, 0)  # a master starts at the first command
            with Nodes(inventory, share_connections=SharedConnectionConfig(do_preconnect=True)) as hosts:
                started = sorted(call.args[1].name for call in start.call_args_list)
                self.assertEqual(started, sorted(n.name for n in hosts))  # each node, before any command

    def test_share_connections_needs_a_config(self) -> None:
        with self.assertRaisesRegex(TypeError, "SharedConnectionConfig or None, not bool"):
            Nodes(self.cluster.config()["inventory"], share_connections=True)  # ty: ignore[invalid-argument-type]  # the test passes a wrong type

    def test_close_stops_each_master_and_leaves_nothing(self) -> None:
        hosts = Nodes(self.cluster.config()["inventory"], share_connections=SharedConnectionConfig())
        sockets = hosts._sockets  # noqa: SLF001  # the test reads the state
        tag = f"ControlPath={sockets}/"
        with tempfile.TemporaryDirectory() as tmp:
            ssh = os.path.join(tmp, "ssh")  # the processes must have the name ssh
            os.symlink(sys.executable, ssh)
            polite = _started([ssh, "-c", SLEEP, tag + "a.sock"])  # stops on SIGTERM
            stubborn = _started([ssh, "-c", IGNORE_TERM, tag + "b.sock"])  # needs SIGKILL
            other = _started([ssh, "-c", SLEEP, "ControlPath=/elsewhere/a.sock"])  # not this client
            named = _started([sys.executable, "-c", SLEEP, tag + "c.sock"])  # not an ssh process
            try:
                time.sleep(0.3)  # the stubborn process sets its handler
                start = time.monotonic()
                hosts.close()
                self.assertLess(time.monotonic() - start, 3.0)  # MASTER_STOP and two scans; a hang is longer
                self.assertEqual(polite.wait(timeout=5), -signal.SIGTERM)
                self.assertEqual(stubborn.wait(timeout=5), -signal.SIGKILL)
                self.assertIsNone(other.poll())
                self.assertIsNone(named.poll())
                self.assertFalse(os.path.exists(sockets))
                hosts.close()  # a second call does nothing
                self.assertEqual(hosts._ssh.control_dir, "")  # noqa: SLF001  # no new master after close
            finally:
                for proc in (polite, stubborn, other, named):
                    proc.kill()
                    proc.wait()

    def test_close_does_not_wait_for_a_zombie(self) -> None:
        hosts = Nodes(self.cluster.config()["inventory"], share_connections=SharedConnectionConfig())
        tag = f"ControlPath={hosts._sockets}/"  # noqa: SLF001  # the test reads the state
        with tempfile.TemporaryDirectory() as tmp:
            ssh = os.path.join(tmp, "ssh")
            os.symlink(sys.executable, ssh)
            polite = _started([ssh, "-c", SLEEP, tag + "a.sock"])
            try:
                with mock.patch.object(_ssh, "signal_process", wraps=_ssh.signal_process) as sent:
                    hosts.close()  # polite becomes a zombie: nothing reaps it during the call
                # The zombie has no command line: close sees it as gone, and sends no SIGKILL.
                self.assertEqual([c.args[1] for c in sent.call_args_list], [signal.SIGTERM])
            finally:
                polite.kill()
                polite.wait()

    def test_a_slow_scan_still_sends_sigterm_first(self) -> None:
        # A scan of /proc can take longer than MASTER_STOP on a loaded host: the first signal is still SIGTERM.
        hosts = Nodes(self.cluster.config()["inventory"], share_connections=SharedConnectionConfig())
        tag = f"ControlPath={hosts._sockets}/"  # noqa: SLF001  # the test reads the state
        scan = _ssh.ssh_processes_with
        with tempfile.TemporaryDirectory() as tmp:
            ssh = os.path.join(tmp, "ssh")
            os.symlink(sys.executable, ssh)
            polite = _started([ssh, "-c", SLEEP, tag + "a.sock"])
            try:
                with (
                    mock.patch.object(_ssh, "ssh_processes_with", side_effect=lambda text: _slow(scan, text)),
                    mock.patch.object(_ssh, "signal_process", wraps=_ssh.signal_process) as sent,
                ):
                    hosts.close()
                self.assertEqual([c.args[1] for c in sent.call_args_list], [signal.SIGTERM])
            finally:
                polite.kill()
                polite.wait()

    def test_do_preconnect_must_be_a_bool(self) -> None:
        with self.assertRaisesRegex(TypeError, "do_preconnect must be a bool, not str"):
            SharedConnectionConfig(do_preconnect="no")  # ty: ignore[invalid-argument-type]  # the test passes a wrong type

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
