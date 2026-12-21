"""The checks of the values that a method sends to a node: a bad value raises InvalidValue, and the node
gets nothing."""

import unittest
from typing import Any, override

from _fake import SDKTestCase

from ktest_api import InvalidValue, Result, _values
from ktest_api._inventory import Node as SiteNode


class CheckTest(unittest.TestCase):
    def test_good_values(self) -> None:
        for name in ("kubelet.service", "kubelet", "getty@tty1.service", "sys-devices-x\\x2d1.device", "kube*"):
            self.assertEqual(_values.unit_name(name), name)
        for value in ("err", "3", "0..3", "debug..err"):
            self.assertEqual(_values.priority(value), value)
        for value in ("-10m", "2026-12-15 10:00:00", "today", "@1765000000", "2026-12-15T10:00:00Z"):
            self.assertEqual(_values.journal_time(value), value)
        for name in ("kubelet", "libc6:amd64", "g++-12"):
            self.assertEqual(_values.package_name(name), name)
        for pattern in ("kube*", "kube?et", "lib[ab]*"):
            self.assertEqual(_values.package_pattern(pattern), pattern)
        self.assertEqual(_values.table("nat"), "nat")
        for ns in ("default", "kube-system", "a1"):
            self.assertEqual(_values.namespace(ns), ns)
        for name in ("web", "system:node:w1", "kube-proxy-x2b9c", "a.b"):
            self.assertEqual(_values.object_name(name), name)
        for version in ("v1", "apps/v1", "rbac.authorization.k8s.io/v1", "flowcontrol.apiserver.k8s.io/v1beta3"):
            self.assertEqual(_values.api_version(version), version)
        for name in ("SRIOV_EN", "NUM_PF_MSIX[1]", "PF_BAR2_SIZE", "ESWITCH_HAIRPIN_DESCRIPTORS[0..2]"):
            self.assertEqual(_values.mlx_setting(name), name)

    def test_bad_values(self) -> None:
        bad: list[tuple[Any, str]] = [
            (_values.unit_name, "kubelet; id"),
            (_values.unit_name, "--file=/etc/shadow"),
            (_values.unit_name, ""),
            (_values.priority, "high"),
            (_values.priority, "0..9"),
            (_values.journal_time, "$(id)"),
            (_values.journal_time, "x" * 41),
            (_values.package_name, "kube*"),
            (_values.package_name, "--admindir=/tmp"),
            (_values.package_pattern, "--admindir=/tmp"),
            (_values.package_pattern, "Kube"),
            (_values.table, "nat; reboot"),
            (_values.namespace, "Kube-System"),
            (_values.namespace, "a/../secrets"),
            (_values.container, "app_1"),
            (_values.object_name, "a/b"),
            (_values.object_name, ".."),
            (_values.object_name, "a%2Fb"),
            (_values.object_name, "a\ud800"),
            (_values.selector_value, "a\ud800"),
            (_values.api_version, "apps/v1/../.."),
            (_values.api_version, "1"),
            (_values.kind, "pods"),
            (_values.kind, "Pod/exec"),
            (_values.mlx_setting, "-y"),
            (_values.mlx_setting, "sriov_en"),
            (_values.mlx_setting, "SRIOV_EN=1"),
            (_values.mlx_setting, "NUM[1"),
        ]
        for check, value in bad:
            with self.assertRaises(InvalidValue, msg=f"{check.__name__}({value!r})"):
                check(value)

    def test_an_interface_name_follows_the_rules_of_the_kernel(self) -> None:
        # Linux permits each name of 1 to 15 bytes with no NUL, "/", ":" or space, except "." and "..".
        # "à" is the bytes C3 A0, and the isspace() of the kernel is true for A0.
        for name in ("eth0", "eth0.100", "veth@if5", "a*b", "a$b", "x" * 15, "é" * 7, "br-[x]", "a\x01b", "..."):
            self.assertEqual(_values.ifname(name), name)
        bad = ["", ".", "..", "x" * 16, "é" * 8, "a/b", "a:1", "a b", "a\tb", "a\nb", "a\x00b", "à", "a\ud800"]
        bad += ["-x", "--help"]  # a program can read it as an option
        for name in bad:
            with self.assertRaises(InvalidValue, msg=repr(name)):
                _values.ifname(name)
        with self.assertRaises(TypeError):
            _values.ifname(1)  # ty: ignore[invalid-argument-type]

    def test_a_lone_surrogate_is_refused(self) -> None:
        _values.no_surrogate("ok text", "a value")  # valid Unicode passes
        with self.assertRaisesRegex(InvalidValue, "surrogate"):
            _values.no_surrogate("a\ud800b", "a value")


class MethodTest(SDKTestCase):
    @override
    def setUp(self) -> None:
        super().setUp()
        self.answer("node_list", [SiteNode("w1", "10.0.0.1", in_cluster=True)])
        self.answer("exec", Result(0, "", "", 0.0))
        self.node = self.node_named("w1")

    def test_a_bad_value_sends_nothing(self) -> None:
        bad_kind: Any = "Pod"  # a value from outside: ty does not see it
        calls: list[Any] = [
            lambda: self.node.journal.entries(units=["kubelet; id"]),
            lambda: self.node.journal.entries(priority="high"),
            lambda: self.node.journal.entries(since="$(id)"),
            lambda: self.node.journal.entries(since=10, units=["kubelet; id"]),  # before the start of the boot
            lambda: self.node.journal.entries(since=10, priority="high"),
            lambda: self.node.journal.entries(since=10, until="$(id)"),
            lambda: self.node.dpkg.packages("--admindir=/tmp"),
            lambda: self.node.dpkg.package("kube*"),
            lambda: self.node.dpkg.files("--admindir=/tmp"),
            lambda: self.node.systemd.boot_timeline(units=["kubelet; id"]),
            lambda: self.t.k8s.get("v1", "Pod", "a/b", "ns"),
            lambda: self.t.k8s.list("v1", "Pod", namespace="a/../secrets"),
            lambda: self.t.k8s.list("v1", "Pod", namespace="ns", all_namespaces=True),
            lambda: self.t.k8s.logs("ns", "p", container="a b"),
            lambda: self.t.k8s.delete("v1", "pods", "x"),
            lambda: self.t.k8s.patch("v1", "Node", "w1", {}, type="apply"),
            lambda: self.t.k8s.scale(bad_kind, "web", "ns", 1),
            lambda: self.t.k8s.scale("Deployment", "web", "ns", -1),
            lambda: self.t.k8s.rollout_restart(bad_kind, "web", "ns"),
        ]
        for call in calls:
            with self.assertRaises(InvalidValue):
                call()
        self.assertEqual([m for m in self.methods() if m != "node_list"], [])

    def test_a_good_value_goes_as_one_argument(self) -> None:
        self.node.journal.entries(units=["kubelet.service"], priority="0..3", since="-10m")
        cmd = self.calls[-1][1]["cmd"]
        self.assertEqual(cmd[cmd.index("-u") + 1], "kubelet.service")
        self.assertIn("--since=-10m", cmd)


if __name__ == "__main__":
    unittest.main()
