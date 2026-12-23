"""The Limits of a client: a read-only Kubernetes client, the kinds, the sizes and the file reads. A
refused call raises Refused before it sends anything."""

import os
import pathlib
import subprocess
import tempfile
import time
import unittest
from collections.abc import Callable
from typing import Any, override
from unittest import mock

import public_calls
import pytest
from _fake import Fake, fake_platform
from fake.cluster import Cluster
from test_contract import CONTRACT, NOT_WRITE_ACTIONS

from ktest_api import Error, InvalidValue, Kubernetes, Limits, Node, NotFound, Platform, Refused, Result, WaitTimeout
from ktest_api._inventory import Node as SiteNode
from ktest_api._kube import Client as KubeClient
from ktest_api._kube import refused_read_only
from ktest_api._proc import Deadline
from ktest_api._ssh import Client as SSHClient

READ_ONLY = Limits(read_only=True)

# Each action of Kubernetes, with arguments.
ACTIONS: dict[str, Callable[[Kubernetes], Any]] = {
    "apply": lambda k: k.apply({"apiVersion": "v1", "kind": "Pod", "metadata": {"name": "x", "namespace": "n"}}),
    "create_namespace": lambda k: k.create_namespace("n"),
    "set_labels": lambda k: k.set_labels("v1", "Pod", "x", {"a": "b"}, namespace="n"),
    "set_annotations": lambda k: k.set_annotations("v1", "Pod", "x", {"a": "b"}, namespace="n"),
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

    def test_each_action_raises_and_sends_nothing(self) -> None:
        k8s = self.k8s()
        for name, call in ACTIONS.items():
            with self.subTest(name=name):
                with self.assertRaises(Refused) as caught:
                    call(k8s)
                self.assertIsInstance(caught.exception, Error)
                self.assertTrue(str(caught.exception).endswith(f": {name}(): the limits refuse it (read_only)"))
        self.assertEqual(self.cluster.api_calls(), [])

    def test_the_client_refuses_each_request_that_changes(self) -> None:
        client = KubeClient(self.cluster.config()["kubeconfig"], limits=READ_ONLY)
        with self.assertRaises(Refused) as caught:
            client.request(Deadline(5), "POST", "/api/v1/namespaces")
        self.assertEqual(str(caught.exception), "POST /api/v1/namespaces: the limits refuse it (read_only)")
        self.assertEqual(self.cluster.api_calls(), [])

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


# Each write action of a node, with arguments.
NODE_ACTIONS: dict[str, Callable[[Node], Any]] = {
    "reboot()": lambda n: n.reboot(),
    "replace_file()": lambda n: n.replace_file("/etc/hosts", b"x"),
    "restore_file()": lambda n: n.restore_file("/etc/hosts"),
    "cri.stop()": lambda n: n.cri.stop("c1"),
    "cri.remove()": lambda n: n.cri.remove("c1"),
    "cri.stop_sandbox()": lambda n: n.cri.stop_sandbox("s1"),
    "cri.remove_sandbox()": lambda n: n.cri.remove_sandbox("s1"),
    "cri.exec()": lambda n: n.cri.exec("c1", ["true"]),
    "cri.pull()": lambda n: n.cri.pull("busybox"),
}


class ReadOnlyNodeTest(unittest.TestCase):
    """A read-only Platform refuses each write action of a node before SSH."""

    @override
    def setUp(self) -> None:
        self.cluster = Cluster(self.enterContext(tempfile.TemporaryDirectory()))
        self.addCleanup(self.cluster.close)
        self.enterContext(mock.patch.dict(os.environ, self.cluster.env()))

    def test_each_write_action_raises_and_runs_nothing(self) -> None:
        p = self.enterContext(Platform(**self.cluster.config(), limits=READ_ONLY))
        node = p.node("a")
        assert node is not None
        ssh_run = self.enterContext(mock.patch.object(SSHClient, "run"))
        boot_id = self.enterContext(mock.patch.object(SSHClient, "boot_id"))
        for call_name, call in NODE_ACTIONS.items():
            with self.subTest(call=call_name), self.assertRaises(Refused) as caught:
                call(node)
            self.assertEqual(str(caught.exception), f"a: {call_name}: the limits refuse it (read_only)")
        ssh_run.assert_not_called()
        boot_id.assert_not_called()

    def test_questions_and_run_work(self) -> None:
        p = self.enterContext(Platform(**self.cluster.config(), limits=READ_ONLY))
        node = p.node("a")
        assert node is not None
        self.assertEqual(node.run(["echo", "x"]).stdout, "x\n")
        self.assertIsInstance(node.boot_id(), str)


# Each write action of a node with arguments of a wrong form and type: read_only refuses it first (6a).
NODE_ACTIONS_BAD: dict[str, Callable[[Node], Any]] = {
    "reboot()": lambda n: n.reboot(via=5, timeout="xx"),  # ty: ignore[invalid-argument-type]
    "replace_file()": lambda n: n.replace_file("x", "text", mode="9"),  # ty: ignore[invalid-argument-type]
    "restore_file()": lambda n: n.restore_file(5, ignore_not_found="no"),  # ty: ignore[invalid-argument-type]
}


class ReadOnlyFirstTest(unittest.TestCase):
    def test_read_only_comes_before_the_check_of_the_arguments(self) -> None:
        fake = Fake()
        fake.answers["node_list"] = lambda **_: [SiteNode("w1", "10.0.0.1", in_cluster=True)]
        node = fake_platform(fake, READ_ONLY).node("w1")
        assert node is not None
        for call_name, call in NODE_ACTIONS_BAD.items():
            with self.subTest(call=call_name), self.assertRaisesRegex(Refused, "read_only"):
                call(node)
        self.assertEqual([m for m, _ in fake.calls if m in ("exec", "boot_id")], [])


class PathQuestionLimitsTest(unittest.TestCase):
    """R4: each path that a caller gives to a node question goes through allowed_file_paths. R5: a relative
    path is a wrong form."""

    @override
    def setUp(self) -> None:
        self.fake = Fake()
        self.fake.answers["node_list"] = lambda **_: [SiteNode("w1", "10.0.0.1", in_cluster=True)]
        self.real = "/etc/hostname"
        self.fake.answers["exec"] = self.answer

    def answer(self, cmd: list[str], **_: Any) -> Result:
        if cmd[0] == "realpath":
            return Result(0, self.real + "\n", "", 0.0)
        if cmd[0] == "cat":
            return Result(0, "b1\n10.0 20.0\nbtime 1000\n", "", 0.0)
        return Result(0, "1000\n", "", 0.0)

    def node(self, limits: Limits) -> Node:
        found = fake_platform(self.fake, limits).node("w1")
        assert found is not None
        return found

    def execs(self) -> list[Any]:
        return [p["cmd"] for m, p in self.fake.calls if m == "exec"]

    def test_a_refused_path_runs_nothing(self) -> None:
        # The old has_file(), real_path(), boot_timeline(files=), package_of() and conntrack() ignored the limit.
        node = self.node(Limits(allowed_file_paths=("/etc/*",)))
        calls: dict[str, Callable[[], Any]] = {
            "has_file": lambda: node.has_file("/root/.ssh/id_ed25519"),
            "real_path": lambda: node.real_path("/root/.ssh/id_ed25519"),
            "boot_timeline": lambda: node.systemd.boot_timeline(files=["/root/.ssh/id_ed25519"]),
            "package_of": lambda: node.dpkg.package_of("/root/.ssh/id_ed25519"),
            "conntrack": node.conntrack,
        }
        for name, call in calls.items():
            self.fake.calls.clear()
            with self.subTest(call=name), self.assertRaises(Refused):
                call()
            self.assertFalse([c for c in self.execs() if c[0] in ("stat", "realpath", "dpkg-query", "grep")], name)

    def test_a_symlink_to_a_refused_path_is_refused(self) -> None:
        self.real = "/root/secret"
        node = self.node(Limits(allowed_file_paths=("/etc/*",)))
        for name, call in (("has_file", node.has_file), ("real_path", node.real_path)):
            with self.subTest(call=name), self.assertRaisesRegex(Refused, "is /root/secret"):
                call("/etc/link")
        with self.assertRaisesRegex(Refused, "is /root/secret"):
            node.systemd.boot_timeline(files=["/etc/link"])

    def test_an_allowed_path_uses_the_real_path(self) -> None:
        node = self.node(Limits(allowed_file_paths=("/etc/*",)))
        self.assertTrue(node.has_file("/etc/link"))
        self.assertIn(["stat", "-L", "--", "/etc/hostname"], self.execs())
        self.assertEqual(node.real_path("/etc/link"), "/etc/hostname")

    def test_a_relative_path_is_a_wrong_form(self) -> None:
        # The old methods sent a relative path to the node: its meaning depends on the directory of the command.
        node = self.node(Limits())
        calls: dict[str, Callable[[], Any]] = {
            "file": lambda: node.file("etc/hostname"),
            "has_file": lambda: node.has_file("etc/hostname"),
            "real_path": lambda: node.real_path("etc/hostname"),
            "certificate": lambda: node.certificate("ca.crt"),
            "pull": lambda: node.pull("var/log", "/tmp/out"),
            "replace_file": lambda: node.replace_file("etc/x.conf", b"x"),
            "restore_file": lambda: node.restore_file("etc/x.conf"),
            "boot_timeline": lambda: node.systemd.boot_timeline(files=["etc/x"]),
            "package_of": lambda: node.dpkg.package_of("bin/ls"),
        }
        for name, call in calls.items():
            with self.subTest(call=name), self.assertRaisesRegex(InvalidValue, "not an absolute path"):
                call()
        self.assertEqual(self.execs(), [])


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

    def test_apply_refuses_a_disallowed_kind_before_sending_any_object(self) -> None:
        k8s = self.k8s(Limits(kinds=frozenset({"ConfigMap"})))
        manifest = [
            {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "a", "namespace": "n"}},
            {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "b", "namespace": "n"}},
        ]
        with self.assertRaisesRegex(Refused, "kind Secret"):
            k8s.apply(manifest)
        self.assertEqual(self.cluster.api_calls(), [])

    def test_a_pod_log_is_of_the_kind_pod(self) -> None:
        with self.assertRaises(Refused):
            self.k8s(Limits(kinds=frozenset({"Node"}))).logs("n", "x")
        self.assertEqual(self.cluster.api_calls(), [])

    def test_the_platform_needs_the_kind_node(self) -> None:
        with self.assertRaises(Refused):
            Platform(**self.cluster.config(), limits=Limits(kinds=frozenset({"Pod"})))

    def test_the_limits_cut_no_list_and_no_log(self) -> None:
        k8s = self.k8s(Limits(read_only=True, kinds=frozenset({"Pod", "Node", "Event"}), max_seconds=30))
        k8s.pods("n")
        k8s.pods("n", limit=50)
        k8s.nodes()
        k8s.events("n")
        k8s.logs("n", "x")
        self.assertEqual(
            [p for _, p in self.cluster.api_calls() if p != "/api/v1"],  # /api/v1: the discovery of the kinds
            [
                "/api/v1/namespaces/n/pods",
                "/api/v1/namespaces/n/pods?limit=50",
                "/api/v1/nodes",
                "/api/v1/namespaces/n/events",
                "/api/v1/namespaces/n/pods/x/log",
            ],
        )

    def test_the_platform_lists_each_node(self) -> None:
        with Platform(**self.cluster.config(), limits=Limits(read_only=True, max_seconds=30)):
            pass
        self.assertIn("/api/v1/nodes", [p for _, p in self.cluster.api_calls()])

    def test_a_name_cannot_add_a_term_to_the_field_selector(self) -> None:
        k8s = self.k8s(Limits())
        for node in ("w1,metadata.name=x", "a/b", "W1"):  # a node name is a DNS subdomain (R9)
            with self.subTest(node=node), self.assertRaises(InvalidValue):
                k8s.pods("n", node=node)
        k8s.pods("n", node="w1")
        k8s.events("n", object_name="a=b")
        paths = [p for _, p in self.cluster.api_calls() if "fieldSelector" in p]
        self.assertIn("fieldSelector=spec.nodeName%3Dw1", paths[0])
        self.assertIn("fieldSelector=involvedObject.name%3Da%5C%3Db", paths[1])


class LimitsValuesTest(unittest.TestCase):
    def test_wrong_values_are_refused(self) -> None:
        for bad in (
            lambda: Limits(max_seconds=0),
            lambda: Limits(max_seconds=-1),
            lambda: Limits(allowed_file_paths=("etc/*",)),
            lambda: Limits(allowed_file_paths=("*",)),
            lambda: Limits(allowed_certificate_paths=("etc/*.crt",)),
        ):
            with self.assertRaises(InvalidValue):
                bad()

    def test_path_refusal(self) -> None:
        limits = Limits(allowed_file_paths=("/etc/host*", "/etc/cni/*", "/proc/meminfo"))
        for path in ("/etc/hostname", "/etc/hosts", "/etc/cni/net.d/10.conflist", "/proc/meminfo"):
            self.assertIsNone(limits.path_refusal(path, "allowed_file_paths"), path)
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
            self.assertIsNotNone(limits.path_refusal(path, "allowed_file_paths"), path)
        self.assertIsNotNone(Limits(allowed_file_paths=()).path_refusal("/etc/hosts", "allowed_file_paths"))
        self.assertIsNone(Limits().path_refusal("/etc/hosts", "allowed_file_paths"))
        self.assertIsNone(limits.path_refusal("/etc/hosts/../x", "allowed_certificate_paths"))  # no limit

    def test_the_two_path_limits_are_separate(self) -> None:
        limits = Limits(allowed_file_paths=("/etc/hosts",), allowed_certificate_paths=("/pki/*.pem",))
        self.assertIsNone(limits.path_refusal("/pki/a.pem", "allowed_certificate_paths"))
        self.assertIsNotNone(limits.path_refusal("/pki/a.pem", "allowed_file_paths"))
        self.assertIsNotNone(limits.path_refusal("/etc/hosts", "allowed_certificate_paths"))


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
        (self.dir / "inside-link").symlink_to(self.dir / "ok")
        os.mkfifo(self.dir / "fifo")

    def node(self, limits: Limits) -> Node:
        p = self.enterContext(Platform(**self.cluster.config(), limits=limits))
        node = p.node("a")
        assert node is not None
        return node

    def limits(self) -> Limits:
        return Limits(
            allowed_file_paths=(
                f"{self.dir}/ok",
                f"{self.dir}/big",
                f"{self.dir}/fifo",
                f"{self.dir}/link",
                f"{self.dir}/n*",
            ),
        )

    def test_an_allowed_file(self) -> None:
        found = self.node(self.limits()).file(f"{self.dir}/ok", max_bytes=10)
        assert found is not None
        self.assertEqual((found.text, found.truncated), ("hello", False))

    def test_max_bytes_cuts_a_long_file(self) -> None:
        node = self.node(self.limits())
        found = node.file(f"{self.dir}/big", max_bytes=10)
        assert found is not None
        self.assertEqual((found.text, found.truncated), ("x" * 10, True))
        whole = node.file(f"{self.dir}/big")
        assert whole is not None
        self.assertEqual((whole.text, whole.truncated), ("x" * 100, False))
        exact = node.file(f"{self.dir}/big", max_bytes=100)
        assert exact is not None
        self.assertEqual((len(exact.text), exact.truncated), (100, False))

    def test_max_bytes_less_than_1_is_refused(self) -> None:
        with self.assertRaises(InvalidValue):
            self.node(self.limits()).file(f"{self.dir}/ok", max_bytes=0)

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
        for max_bytes in (10, None):
            started = time.monotonic()
            with self.assertRaises(WaitTimeout):
                self.node(self.limits()).file(f"{self.dir}/fifo", timeout=1, max_bytes=max_bytes)
            self.assertLess(time.monotonic() - started, 10)

    def test_the_node_ends_the_read_at_max_seconds(self) -> None:
        limits = Limits(allowed_file_paths=(f"{self.dir}/fifo",), max_seconds=1)
        started = time.monotonic()
        with self.assertRaisesRegex(WaitTimeout, r"timeout -k 2 (?:0\.\d{3}|1\.000) cat --"):
            self.node(limits).file(f"{self.dir}/fifo", timeout=60)
        self.assertLess(time.monotonic() - started, 5)  # the node ends it, not the local deadline (1 s + 5 s)

    def test_the_read_always_runs_in_timeout(self) -> None:
        node = self.node(Limits())
        with mock.patch.object(node._ssh, "run", wraps=node._ssh.run) as run:  # noqa: SLF001  # the test counts the SSH calls
            node.file(f"{self.dir}/ok")
            node.file(f"{self.dir}/ok", max_bytes=3)
        sent = [(c.args[2], c.kwargs["end_on_node"]) for c in run.call_args_list]
        self.assertEqual(sent[0], (["cat", "--", f"{self.dir}/ok"], True))
        self.assertEqual(sent[1], (["head", "-c", "4", "--", f"{self.dir}/ok"], True))

    def test_the_read_uses_the_checked_real_path(self) -> None:
        node = self.node(Limits(allowed_file_paths=(f"{self.dir}/*",)))
        with mock.patch.object(node._ssh, "run", wraps=node._ssh.run) as run:  # noqa: SLF001  # the test reads the argv
            found = node.file(f"{self.dir}/inside-link")
        assert found is not None
        self.assertEqual(found.path, f"{self.dir}/inside-link")
        self.assertEqual(run.call_args_list[-1].args[2], ["cat", "--", f"{self.dir}/ok"])

    def test_a_nul_character_is_a_wrong_form(self) -> None:
        # R5: each path of the caller is checked first, with and without limits: InvalidValue, nothing runs.
        with self.assertRaisesRegex(InvalidValue, "NUL"):
            self.node(self.limits()).file(f"{self.dir}/ok\x00x")

    def test_a_lone_surrogate_is_a_wrong_form(self) -> None:
        with self.assertRaisesRegex(InvalidValue, "not valid Unicode"):
            self.node(self.limits()).file(f"{self.dir}/ok\ud800x")

    def test_without_limits_the_file_is_read_whole(self) -> None:
        node = self.node(Limits())
        found = node.file(f"{self.dir}/link")
        assert found is not None
        self.assertEqual((found.text, found.truncated), ("outside", False))


class CertificateLimitsTest(unittest.TestCase):
    """node.certificate() with allowed_certificate_paths. The fake ssh runs openssl on this machine."""

    @override
    def setUp(self) -> None:
        self.cluster = Cluster(self.enterContext(tempfile.TemporaryDirectory()))
        self.addCleanup(self.cluster.close)
        self.enterContext(mock.patch.dict(os.environ, self.cluster.env()))
        self.dir = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.outside = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        for cert in (self.dir / "ca.crt", self.outside / "other.crt"):
            subprocess.run(
                ["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes"]
                + ["-keyout", str(cert.with_suffix(".key")), "-out", str(cert), "-subj", "/CN=test", "-days", "1"],
                check=True,
                capture_output=True,
            )
        (self.dir / "link.crt").symlink_to(self.outside / "other.crt")

    def node(self, limits: Limits) -> Node:
        p = self.enterContext(Platform(**self.cluster.config(), limits=limits))
        node = p.node("a")
        assert node is not None
        return node

    def limits(self) -> Limits:
        return Limits(allowed_certificate_paths=(f"{self.dir}/*.crt",))

    def test_an_allowed_certificate(self) -> None:
        cert = self.node(self.limits()).certificate(f"{self.dir}/ca.crt")
        assert cert is not None
        self.assertIn("CN=test", cert.subject)

    def test_a_missing_certificate(self) -> None:
        self.assertIsNone(self.node(self.limits()).certificate(f"{self.dir}/none.crt"))

    def test_refused_paths_run_no_openssl(self) -> None:
        node = self.node(self.limits())
        for path in (f"{self.outside}/other.crt", f"{self.dir}/ca.key", f"{self.dir}/../x.crt"):
            with mock.patch.object(node, "run", wraps=node.run) as run, self.assertRaises(Refused, msg=path):
                node.certificate(path)
            self.assertFalse([c for c in run.call_args_list if c.args[0][0] == "openssl"], path)
        with mock.patch.object(node, "run", wraps=node.run) as run, self.assertRaises(InvalidValue):
            node.certificate("ca.crt")  # R5: a relative path is a wrong form
        self.assertEqual(run.call_args_list, [])

    def test_a_symlink_to_a_refused_path_is_refused_after_realpath(self) -> None:
        with self.assertRaises(Refused) as caught:
            self.node(self.limits()).certificate(f"{self.dir}/link.crt")
        self.assertIn(f"is {self.outside}/other.crt", str(caught.exception))

    def test_openssl_reads_the_real_path_that_the_limit_checks(self) -> None:
        (self.dir / "alias.crt").symlink_to(self.dir / "ca.crt")
        node = self.node(self.limits())
        with mock.patch.object(node, "run", wraps=node.run) as run:
            cert = node.certificate(f"{self.dir}/alias.crt")
        assert cert is not None
        self.assertEqual(cert.path, f"{self.dir}/alias.crt")
        openssl = [c.args[0] for c in run.call_args_list if c.args[0][0] == "openssl"]
        self.assertEqual([argv[-1] for argv in openssl], [f"{self.dir}/ca.crt"])

    def test_an_empty_tuple_allows_no_certificate(self) -> None:
        with self.assertRaises(Refused):
            self.node(Limits(allowed_certificate_paths=())).certificate(f"{self.dir}/ca.crt")

    def test_none_is_no_limit(self) -> None:
        node = self.node(Limits(allowed_file_paths=()))  # the file limit does not apply to certificates
        cert = node.certificate(f"{self.dir}/link.crt")
        assert cert is not None
        self.assertIn("CN=test", cert.subject)

    def test_the_certificate_limit_does_not_allow_file(self) -> None:
        node = self.node(Limits(allowed_file_paths=(), allowed_certificate_paths=(f"{self.dir}/*",)))
        with self.assertRaises(Refused):
            node.file(f"{self.dir}/ca.key")


class PullLimitsTest(unittest.TestCase):
    """node.pull() with allowed_file_paths. The fake ssh runs tar on this machine."""

    @override
    def setUp(self) -> None:
        self.cluster = Cluster(self.enterContext(tempfile.TemporaryDirectory()))
        self.addCleanup(self.cluster.close)
        self.enterContext(mock.patch.dict(os.environ, self.cluster.env()))
        self.dir = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.local = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())) / "out"
        (self.dir / "logs").mkdir()
        (self.dir / "logs" / "a.log").write_text("a")
        (self.dir / "mixed").mkdir()
        (self.dir / "mixed" / "a.log").write_text("a")
        (self.dir / "mixed" / "key").write_text("k")
        (self.dir / "link").symlink_to(self.dir / "mixed")

    def node(self, limits: Limits) -> Node:
        p = self.enterContext(Platform(**self.cluster.config(), limits=limits))
        node = p.node("a")
        assert node is not None
        return node

    def limits(self) -> Limits:
        return Limits(allowed_file_paths=(f"{self.dir}/logs*", f"{self.dir}/link", f"{self.dir}/mixed*.log"))

    def test_an_allowed_directory(self) -> None:
        self.node(self.limits()).pull(f"{self.dir}/logs", str(self.local))
        self.assertEqual((self.local / "a.log").read_text(), "a")

    def test_a_file_that_does_not_match_refuses_the_pull(self) -> None:
        node = self.node(Limits(allowed_file_paths=(f"{self.dir}/mixed*",)))
        node.pull(f"{self.dir}/mixed", str(self.local))  # each file matches
        node = self.node(Limits(allowed_file_paths=(f"{self.dir}/mixed", f"{self.dir}/mixed/*.log")))
        with self.assertRaises(Refused) as caught:
            node.pull(f"{self.dir}/mixed", str(self.local / "2"))
        self.assertIn("mixed/key", str(caught.exception))
        self.assertFalse((self.local / "2").exists())

    def test_a_symlink_to_a_refused_directory_is_refused_after_realpath(self) -> None:
        with self.assertRaises(Refused) as caught:
            self.node(self.limits()).pull(f"{self.dir}/link", str(self.local))
        self.assertIn(f"is {self.dir}/mixed", str(caught.exception))

    def test_a_missing_directory(self) -> None:
        with self.assertRaises(NotFound):
            self.node(self.limits()).pull(f"{self.dir}/logs2", str(self.local))

    def test_none_is_no_limit(self) -> None:
        self.node(Limits(allowed_certificate_paths=())).pull(f"{self.dir}/link", str(self.local))
        self.assertEqual((self.local / "key").read_text(), "k")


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
        with self.assertRaisesRegex(WaitTimeout, "timeout -k 2 1.000 sleep 10"):
            node.run(["sleep", "10"], timeout=60)
        self.assertLess(time.monotonic() - started, 5)  # the node ends it, not the local deadline (1 s + 5 s)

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
            ("GET", "/api/v1/nodes/w1/proxy/stats"),
            ("GET", "/api/v1/nodes/w1/proxy/stats/summary/x"),
            ("GET", "/api/v1/nodes/w1/proxy/configz/x"),
            ("GET", "/api/v1/nodes/w1/proxy/logs/"),
            ("GET", "/api/v1/namespaces/n/services/x/proxy/stats/summary"),
            ("GET", "/apis/x.io/v1/nodes/w1/proxy/stats/summary"),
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
            "/api/v1/nodes/w1/proxy/stats/summary",
            "/api/v1/nodes/w1/proxy/configz",
            "/apis/apps/v1/namespaces/n/deployments/x/status",
        ):
            self.assertFalse(refused_read_only("GET", path), path)


if __name__ == "__main__":
    unittest.main()


# --- C6: read_only refuses each write action first; a path of the caller meets allowed_file_paths ------------

WRONG = object()  # a wrong value for each parameter: of no type that a method takes

# The parameters that an action must read before it can refuse, and why. They get a valid value.
READ_BEFORE_REFUSAL: dict[str, str] = {
    "Osb.cold_boot.node": "the limits are the limits of the node: the node comes first (its docstring)",
}


def write_actions() -> list[str]:
    """The write actions: each action of CONTRACT that is not in NOT_WRITE_ACTIONS. Raises nothing."""
    return [n for n, e in CONTRACT.items() if e.kind == "action" and n not in NOT_WRITE_ACTIONS]


@pytest.mark.parametrize("name", write_actions())
def test_read_only_refuses_a_write_action_with_wrong_values(name: str) -> None:
    given = {p.name: WRONG for p in public_calls.parameters(name) if f"{name}.{p.name}" not in READ_BEFORE_REFUSAL}
    done = public_calls.attempt(name, given, limits=READ_ONLY)
    assert isinstance(done.error, Refused), f"{name} with wrong values: {done.error!r}"
    assert not done.calls, f"{name}: a refused call goes out: {done.calls}"


def test_the_write_actions_are_found() -> None:
    found = set(write_actions())
    assert {"Kubernetes.apply", "Node.reboot", "Cri.stop", "Ansible.play", "Osb.cold_boot"} <= found, found


# Each limit of a path: a path outside the patterns.
PATH_LIMITS = Limits(allowed_file_paths=("/etc/kubernetes/*",), allowed_certificate_paths=("/etc/kubernetes/*",))
OUTSIDE = "/root/secret"
PATH_PARAMS = frozenset({"path", "paths", "files", "remote"})

# The path parameters that the file limits do not guard, and why.
NOT_A_NODE_PATH: dict[str, str] = {
    "Package.file.path": "a path in the package: the package is not a file of the node",
    "Package.extract.path": "a path in the package: the package is not a file of the node",
    "Image.file.path": "a path in the layers of the image: the image is not a file of the node",
    "Image.extract.path": "a path in the layers of the image: the image is not a file of the node",
    "Limits.path_refusal.path": "the check of the limits itself",
    "Node.replace_file.path": "a write: read_only refuses it; allowed_file_paths limits the reads (docs/limits.md)",
    "Node.restore_file.path": "a write: read_only refuses it; allowed_file_paths limits the reads (docs/limits.md)",
}


def path_params() -> list[tuple[str, str]]:
    """The (method, parameter) pairs of each public method with a parameter named path, paths, files or
    remote. Raises nothing."""
    return [
        (n, p.name) for n in public_calls.public_names() for p in public_calls.parameters(n) if p.name in PATH_PARAMS
    ]


@pytest.mark.parametrize(("name", "param"), path_params())
def test_a_path_of_the_caller_meets_the_file_limits(name: str, param: str) -> None:
    if f"{name}.{param}" in NOT_A_NODE_PATH:
        return
    value = [OUTSIDE] if param in ("paths", "files") else OUTSIDE
    done = public_calls.attempt(name, {param: value}, limits=PATH_LIMITS)
    assert isinstance(done.error, Refused), f"{name}({param}={value!r}): {done.error!r}"
    assert not any(OUTSIDE in str(c) for c in done.calls), f"{name}: the path goes out: {done.calls}"


def test_not_a_node_path_has_only_real_parameters() -> None:
    assert sorted(set(NOT_A_NODE_PATH) - {f"{n}.{p}" for n, p in path_params()}) == []
