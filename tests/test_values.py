"""The checks of the values that a method sends to a node: a bad value raises InvalidValue, and the node
gets nothing."""

import unittest
from typing import Any, override

from _fake import SDKTestCase

from ktest_api import InvalidValue, Result
from ktest_api import _values
from ktest_api.engine.site import Node as SiteNode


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
        ]
        for check, value in bad:
            with self.assertRaises(InvalidValue, msg=f"{check.__name__}({value!r})"):
                check(value)


class MethodTest(SDKTestCase):
    @override
    def setUp(self) -> None:
        super().setUp()
        self.answer("node_list", [SiteNode("w1", "10.0.0.1", in_cluster=True)])
        self.answer("exec", Result(0, "", "", 0.0))
        self.node = self.t.node("w1")

    def test_a_bad_value_sends_nothing(self) -> None:
        calls: list[Any] = [
            lambda: self.node.journal(units=["kubelet; id"]),
            lambda: self.node.journal(priority="high"),
            lambda: self.node.journal(since="$(id)"),
            lambda: self.node.packages("--admindir=/tmp"),
            lambda: self.node.package("kube*"),
            lambda: self.node.package_files("--admindir=/tmp"),
            lambda: self.node.boot_timeline(units=["kubelet; id"]),
        ]
        for call in calls:
            with self.assertRaises(InvalidValue):
                call()
        self.assertEqual([m for m in self.methods() if m == "exec"], [])

    def test_a_good_value_goes_as_one_argument(self) -> None:
        self.node.journal(units=["kubelet.service"], priority="0..3", since="-10m")
        cmd = self.calls[-1][1]["cmd"]
        self.assertEqual(cmd[cmd.index("-u") + 1], "kubelet.service")
        self.assertIn("--since=-10m", cmd)


if __name__ == "__main__":
    unittest.main()
