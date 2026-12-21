"""The type checks of the values of the caller that tests/input_cases.py does not cover: a value of a wrong
type raises TypeError that names the parameter, and nothing runs. A wrong value raises InvalidValue."""

import math
import re
import unittest
from collections.abc import Callable
from typing import Any, override

import public_calls
import pytest
from _fake import Fake, SDKTestCase, fake_platform

from ktest_api import Ansible, InvalidValue, JSONError, Kubernetes, Limits, Platform, Pod, _values, seconds
from ktest_api._inventory import Node as SiteNode
from ktest_api._json import plain
from ktest_api.concourse import Concourse
from ktest_api.deb import Package, Repository
from ktest_api.device import Device, Mlx
from ktest_api.net import Interface, ProbeResult
from ktest_api.osb import Osb
from ktest_api.registry import Image
from ktest_api.shields import Shields

NODES = [SiteNode("w1", "10.0.0.1", in_cluster=True)]


class CheckerTest(unittest.TestCase):
    def test_each_checker_refuses_a_value_that_is_not_a_str(self) -> None:
        checkers: list[Any] = [
            _values.unit_name,
            _values.exact_unit_name,
            _values.journal_time,
            _values.file_mode,
            _values.package_name,
            _values.package_pattern,
            _values.table,
            _values.service_name,
            _values.container,
            _values.node_name,
            _values.api_version,
            _values.kind,
            _values.mlx_setting,
            _values.device_address,
            _values.runtime_id,
            _values.sysctl_path,
            _values.dns_name,
            _values.dns_type,
            _values.ip_address,
            _values.mac_address,
        ]
        for check in checkers:
            for value in (5, None, ["x"], b"x"):
                with self.subTest(check=check.__name__, value=value), self.assertRaisesRegex(TypeError, " must be "):
                    check(value)

    def test_an_int_is_not_an_ip_address(self) -> None:
        with self.assertRaisesRegex(TypeError, "the IP address must be a str, not int"):
            _values.ip_address(5)  # ty: ignore[invalid-argument-type]


class SecondsTest(unittest.TestCase):
    def test_a_value_of_a_wrong_type_raises_type_error(self) -> None:
        for value in (True, None, [1], b"1s"):
            with self.subTest(value=value), self.assertRaisesRegex(TypeError, "a duration must be"):
                seconds(value)  # ty: ignore[invalid-argument-type]

    def test_a_negative_or_nan_value_raises_invalid_value(self) -> None:
        for value in (-1, -0.5, "-3", math.nan, "nan"):
            with self.subTest(value=value), self.assertRaises(InvalidValue):
                seconds(value)

    def test_good_values(self) -> None:
        self.assertEqual(seconds(0), 0.0)
        self.assertEqual(seconds("1m30s"), 90.0)
        self.assertEqual(seconds(2.5), 2.5)


class PlainTest(unittest.TestCase):
    def test_bytes_that_are_not_utf8_raise_invalid_value(self) -> None:
        with self.assertRaisesRegex(InvalidValue, "not UTF-8"):
            plain({"data": b"\xff\xfe"})
        self.assertEqual(plain({"data": b"ok"}), {"data": "ok"})


class LimitsTest(unittest.TestCase):
    def test_a_str_is_not_a_collection(self) -> None:
        for field in ("kinds", "allowed_file_paths", "allowed_certificate_paths"):
            with self.subTest(field=field), self.assertRaisesRegex(TypeError, f"{field} must be a collection"):
                Limits(**{field: "/etc/*"})  # ty: ignore[invalid-argument-type]

    def test_an_item_that_is_not_a_str_raises_type_error(self) -> None:
        with self.assertRaisesRegex(TypeError, "an item of kinds must be a str"):
            Limits(kinds=frozenset({1}))  # ty: ignore[invalid-argument-type]
        with self.assertRaisesRegex(TypeError, "an item of allowed_file_paths must be a str"):
            Limits(allowed_file_paths=(None,))  # ty: ignore[invalid-argument-type]

    def test_read_only_and_max_seconds_types(self) -> None:
        with self.assertRaisesRegex(TypeError, "read_only must be a bool"):
            Limits(read_only="yes")  # ty: ignore[invalid-argument-type]
        for value in ("30", True):
            with self.subTest(value=value), self.assertRaisesRegex(TypeError, "max_seconds must be a number"):
                Limits(max_seconds=value)  # ty: ignore[invalid-argument-type]
        with self.assertRaises(InvalidValue):
            Limits(max_seconds=math.nan)

    def test_a_list_or_a_set_becomes_a_tuple_or_a_frozenset(self) -> None:
        limits = Limits(kinds={"Pod"}, allowed_file_paths=["/etc/*"])  # ty: ignore[invalid-argument-type]
        self.assertEqual(limits.kinds, frozenset({"Pod"}))
        self.assertEqual(limits.allowed_file_paths, ("/etc/*",))
        self.assertEqual(hash(limits), hash(Limits(kinds=frozenset({"Pod"}), allowed_file_paths=("/etc/*",))))


class NodeTypeTest(SDKTestCase):
    @override
    def setUp(self) -> None:
        super().setUp()
        self.answer("node_list", NODES)

    def execs(self) -> list[Any]:
        return [p for m, p in self.calls if m == "exec"]

    def test_replace_file_refuses_content_that_is_not_bytes(self) -> None:
        with self.assertRaisesRegex(TypeError, "content must be a bytes, not str"):
            self.node_named("w1").replace_file("/etc/x.conf", "text")  # ty: ignore[invalid-argument-type]
        self.assertEqual(self.execs(), [])

    def test_cri_refuses_a_pod_that_is_not_a_pod(self) -> None:
        cri = self.node_named("w1").cri
        with self.assertRaisesRegex(TypeError, "pod must be a Pod, not str"):
            cri.sandbox("web")  # ty: ignore[invalid-argument-type]
        with self.assertRaisesRegex(TypeError, "pod must be a Pod, not str"):
            cri.containers(pod="web")  # ty: ignore[invalid-argument-type]
        self.assertEqual(self.execs(), [])

    def test_cri_exec_refuses_a_str_argv(self) -> None:
        with self.assertRaisesRegex(TypeError, "argv must be a list of str, not str"):
            self.node_named("w1").cri.exec("abc", "ls -l")  # ty: ignore[invalid-argument-type]
        self.assertEqual(self.execs(), [])

    def test_journal_tail_must_be_an_int(self) -> None:
        for value in ("10", 1.5, True):
            with self.subTest(value=value), self.assertRaisesRegex(TypeError, "tail must be an int"):
                self.node_named("w1").journal.entries(tail=value)  # ty: ignore[invalid-argument-type]
        self.assertEqual(self.execs(), [])

    def test_probe_count(self) -> None:
        probe = self.node_named("w1").netns.probe("10.0.0.2")
        with self.assertRaisesRegex(TypeError, "n must be an int, not str"):
            probe.count("3")  # ty: ignore[invalid-argument-type]
        with self.assertRaises(InvalidValue):
            probe.count(0)
        self.assertIs(probe.count(5), probe)

    def test_osb_checks_the_node_and_the_timeout_before_the_request(self) -> None:
        osb = Osb("http://127.0.0.1:1")
        with self.assertRaisesRegex(TypeError, "node must be a Node, not str"):
            osb.entry("w1")  # ty: ignore[invalid-argument-type]
        with self.assertRaisesRegex(TypeError, "node must be a Node, not str"):
            osb.cold_boot("w1")  # ty: ignore[invalid-argument-type]
        with self.assertRaises(InvalidValue):  # the old code sent the GET first: Unreachable
            osb.cold_boot(self.node_named("w1"), timeout=-1)
        with self.assertRaises(InvalidValue):
            osb.entry(self.node_named("w1"), timeout=-1)


class ImageTest(unittest.TestCase):
    def test_the_path_must_be_a_str(self) -> None:
        image = Image("localhost/tool:1")
        with self.assertRaisesRegex(TypeError, "path must be a str, not int"):
            image.file(5)  # ty: ignore[invalid-argument-type]
        with self.assertRaisesRegex(TypeError, "path must be a str, not list"):
            image.extract(["/opt/tool"], "/tmp/x")  # ty: ignore[invalid-argument-type]


class BooleanAndPathTest(unittest.TestCase):
    def test_boolean_refuses_a_value_that_is_not_a_bool(self) -> None:
        for value in (1, 0, "yes", None, "False"):
            with self.subTest(value=value), self.assertRaisesRegex(TypeError, "sudo must be a bool, not "):
                _values.boolean(value, "sudo")
        self.assertIs(_values.boolean(False, "sudo"), False)

    def test_absolute_path(self) -> None:
        self.assertEqual(_values.absolute_path("/etc/hosts", "the path"), "/etc/hosts")
        for value in ("etc/hosts", "", "./x", "~/x", "/etc/\x00x"):
            with self.subTest(value=value), self.assertRaises(InvalidValue):
                _values.absolute_path(value, "the path")
        with self.assertRaisesRegex(TypeError, "the path must be a str, not int"):
            _values.absolute_path(5, "the path")


# The table of the values of the caller that are not str: bools, counts, datetimes, mappings, functions and
# optional filters. Each row is (the name, the call on a Platform with the fake clients, the exception, a part
# of its message). The call must raise before a fake client gets a call. The rows pin the rules of
# docs/values.md: a bool is a bool, a count is an int, "" is not "no filter", and a node name is a DNS subdomain.
Row = tuple[str, Callable[[Any], object], type[Exception], str]  # Any: the rows give values of wrong types

POD = Pod.from_raw({"metadata": {"name": "a", "namespace": "n", "uid": "u"}, "spec": {"nodeName": "w1"}})


def untyped(value: object) -> Any:
    """Returns the value as Any: a row calls it with values of wrong types."""
    return value


def _w1(p: Platform) -> Any:
    node = p.node("w1")
    assert node is not None
    return node


CALLER_VALUES: list[Row] = [
    # bool parameters (4c)
    ("k8s.health raw", lambda p: p.k8s.health(raw=1), TypeError, "raw must be a bool"),
    ("k8s.logs previous", lambda p: p.k8s.logs("n", "a", previous="no"), TypeError, "previous must be a bool"),
    ("k8s.list all_namespaces", lambda p: p.k8s.list("v1", "Pod", all_namespaces=1), TypeError, "all_namespaces"),
    ("k8s.pod raw", lambda p: p.k8s.pod("n", "a", raw="yes"), TypeError, "raw must be a bool"),
    ("k8s.pods raw", lambda p: p.k8s.pods(raw=1), TypeError, "raw must be a bool"),
    ("k8s.node raw", lambda p: p.k8s.node("w1", raw=1), TypeError, "raw must be a bool"),
    ("k8s.nodes raw", lambda p: p.k8s.nodes(raw=1), TypeError, "raw must be a bool"),
    ("k8s.usage raw", lambda p: p.k8s.usage("w1", raw=1), TypeError, "raw must be a bool"),
    ("k8s.events warnings_only", lambda p: p.k8s.events(warnings_only="no"), TypeError, "warnings_only must be"),
    ("k8s.workloads raw", lambda p: p.k8s.workloads("Deployment", raw=1), TypeError, "raw must be a bool"),
    (
        "k8s.delete ignore_not_found",
        lambda p: p.k8s.delete("v1", "Pod", "a", "n", ignore_not_found=1),
        TypeError,
        "ignore_not_found",
    ),
    (
        "k8s.patch ignore_not_found",
        lambda p: p.k8s.patch("v1", "Pod", "a", {}, "n", ignore_not_found="x"),
        TypeError,
        "ignore_not_found",
    ),
    (
        "wait.node_ready check",
        lambda p: p.wait.node_ready("w1", timeout=0, check="no"),
        TypeError,
        "check must be a bool",
    ),
    (
        "wait.pods_settled check",
        lambda p: p.wait.pods_settled("w1", timeout=0, check=0),
        TypeError,
        "check must be a bool",
    ),
    ("wait.pods_ready check", lambda p: p.wait.pods_ready(timeout=0, check=0), TypeError, "check must be a bool"),
    ("wait.until check", lambda p: p.wait.until(lambda: 1, check=0), TypeError, "check must be a bool"),
    ("cri.sandboxes raw", lambda p: _w1(p).cri.sandboxes(raw=1), TypeError, "raw must be a bool"),
    ("cri.inspect sandbox", lambda p: _w1(p).cri.inspect("c1", sandbox="no"), TypeError, "sandbox must be a bool"),
    ("cri.images raw", lambda p: _w1(p).cri.images(raw=1), TypeError, "raw must be a bool"),
    ("cri.exec check", lambda p: _w1(p).cri.exec("c1", ["ls"], check=0), TypeError, "check must be a bool"),
    (
        "cri.remove ignore_not_found",
        lambda p: _w1(p).cri.remove("c1", ignore_not_found=1),
        TypeError,
        "ignore_not_found",
    ),
    # counts (4a)
    ("k8s.logs tail str", lambda p: p.k8s.logs("n", "a", tail="10"), TypeError, "tail must be an int"),
    ("k8s.logs max_bytes bool", lambda p: p.k8s.logs("n", "a", max_bytes=True), TypeError, "max_bytes must be an int"),
    ("k8s.log_lines tail float", lambda p: p.k8s.log_lines("n", "a", tail=1.5), TypeError, "tail must be an int"),
    ("k8s.list limit", lambda p: p.k8s.list("v1", "Pod", limit="5"), TypeError, "limit must be an int"),
    ("k8s.list limit 0", lambda p: p.k8s.list("v1", "Pod", limit=0), InvalidValue, "limit 0"),
    ("k8s.pods limit", lambda p: p.k8s.pods(limit=True), TypeError, "limit must be an int"),
    ("k8s.nodes limit", lambda p: p.k8s.nodes(limit="1"), TypeError, "limit must be an int"),
    ("k8s.events limit", lambda p: p.k8s.events(limit=2.0), TypeError, "limit must be an int"),
    ("k8s.scale replicas", lambda p: p.k8s.scale("Deployment", "a", "n", "3"), TypeError, "replicas must be"),
    ("k8s.scale replicas -1", lambda p: p.k8s.scale("Deployment", "a", "n", -1), InvalidValue, "replicas -1"),
    (
        "wait.pods_ready min_count",
        lambda p: p.wait.pods_ready(min_count="1", timeout=0),
        TypeError,
        "min_count must be",
    ),
    ("cri.logs tail", lambda p: _w1(p).cri.logs("c1", tail="5"), TypeError, "tail must be an int"),
    ("cri.log_lines max_bytes", lambda p: _w1(p).cri.log_lines("c1", max_bytes=True), TypeError, "max_bytes"),
    # datetimes (4f)
    ("k8s.log_lines since", lambda p: p.k8s.log_lines("n", "a", since="2026"), TypeError, "since must be a datetime"),
    ("cri.log_lines since", lambda p: _w1(p).cri.log_lines("c1", since="2026"), TypeError, "since must be a datetime"),
    # mappings and bodies (4g)
    (
        "k8s.set_labels str",
        lambda p: p.k8s.set_labels("v1", "Node", "w1", "a=b"),
        TypeError,
        "labels must be a mapping",
    ),
    ("k8s.set_labels value", lambda p: p.k8s.set_labels("v1", "Node", "w1", {"a": 1}), TypeError, "a value of labels"),
    ("k8s.set_annotations str", lambda p: p.k8s.set_annotations("v1", "Node", "w1", "a=b"), TypeError, "annotations"),
    ("k8s.create_namespace labels", lambda p: p.k8s.create_namespace("n", labels="ab"), TypeError, "labels must be"),
    (
        "k8s.create_namespace None value",
        lambda p: p.k8s.create_namespace("n", labels={"a": None}),
        TypeError,
        "a value of labels",
    ),
    ("k8s.patch str", lambda p: p.k8s.patch("v1", "Pod", "a", "x", "n"), TypeError, "patch must be a mapping"),
    ("k8s.apply None", lambda p: p.k8s.apply(None), TypeError, "manifest must be"),
    ("k8s.apply int", lambda p: p.k8s.apply(5), TypeError, "manifest must be"),
    ("k8s.apply list of str", lambda p: p.k8s.apply(["kind: Pod"]), TypeError, "an item of manifest"),
    # functions
    ("wait.until fn", lambda p: p.wait.until(5), TypeError, "fn must be a function"),
    ("wait.until status", lambda p: p.wait.until(lambda: 1, status=5), TypeError, "status must be a function"),
    # "" is not "no filter" (4d)
    ("k8s.pods node", lambda p: p.k8s.pods(node=""), InvalidValue, "not a node name"),
    ("k8s.pods name", lambda p: p.k8s.pods(name=""), InvalidValue, 'name is ""'),
    (
        "k8s.list label_selector",
        lambda p: p.k8s.list("v1", "Pod", label_selector=""),
        InvalidValue,
        'label_selector is ""',
    ),
    (
        "k8s.list field_selector",
        lambda p: p.k8s.list("v1", "Pod", field_selector=""),
        InvalidValue,
        'field_selector is ""',
    ),
    ("k8s.events object_name", lambda p: p.k8s.events(object_name=""), InvalidValue, 'object_name is ""'),
    (
        "wait.pods_ready node",
        lambda p: p.wait.pods_ready(node="", timeout=0, check=False),
        InvalidValue,
        "not a node name",
    ),
    ("cri.sandboxes namespace", lambda p: _w1(p).cri.sandboxes(namespace=""), InvalidValue, 'namespace is ""'),
    ("cri.containers state", lambda p: _w1(p).cri.containers(state=""), InvalidValue, 'state is ""'),
    # one node-name check (R9, 4b)
    ("k8s.node", lambda p: p.k8s.node("w1:10250"), InvalidValue, "not a node name"),
    ("k8s.cordon", lambda p: p.k8s.cordon("w1,x"), InvalidValue, "not a node name"),
    ("k8s.uncordon", lambda p: p.k8s.uncordon("W1"), InvalidValue, "not a node name"),
    ("wait.node_ready", lambda p: p.wait.node_ready("w1:1", timeout=0), InvalidValue, "not a node name"),
    ("wait.new_boot", lambda p: p.wait.new_boot("w1/x", "b1", timeout=0), InvalidValue, "not a node name"),
    (
        "wait.pods_settled",
        lambda p: p.wait.pods_settled("w1,metadata.name=x", timeout=0),
        InvalidValue,
        "not a node name",
    ),
    (
        "wait.pods_settled namespace",
        lambda p: p.wait.pods_settled("w1", namespace="N S", timeout=0),
        InvalidValue,
        "namespace",
    ),
    # durations of the container runtime (R7)
    ("cri.stop grace", lambda p: _w1(p).cri.stop("c1", grace="1.5s"), InvalidValue, "whole seconds"),
    ("cri.remove grace", lambda p: _w1(p).cri.remove("c1", grace="x"), InvalidValue, "not a duration"),
    ("cri.exec timeout", lambda p: _w1(p).cri.exec("c1", ["ls"], timeout="x"), InvalidValue, "not a duration"),
    # the objects of the caller (4k)
    ("pod_netns", lambda p: p.pod_netns("web"), TypeError, "pod must be a Pod"),
    # the bool parameters of the node modules (4c)
    ("node.run sudo", lambda p: _w1(p).run(["true"], sudo=1), TypeError, "sudo must be a bool"),
    ("node.run check", lambda p: _w1(p).run(["true"], check="no"), TypeError, "check must be a bool"),
    ("node.facts raw", lambda p: _w1(p).facts(raw=1), TypeError, "raw must be a bool"),
    ("node.kernel_cmdline raw", lambda p: _w1(p).kernel_cmdline(raw=1), TypeError, "raw must be a bool"),
    ("node.conntrack raw", lambda p: _w1(p).conntrack(raw=1), TypeError, "raw must be a bool"),
    ("node.kernel_modules raw", lambda p: _w1(p).kernel_modules(raw=1), TypeError, "raw must be a bool"),
    ("node.file sudo", lambda p: _w1(p).file("/etc/x", sudo=None), TypeError, "sudo must be a bool"),
    ("node.has_file sudo", lambda p: _w1(p).has_file("/etc/x", sudo="yes"), TypeError, "sudo must be a bool"),
    ("node.real_path sudo", lambda p: _w1(p).real_path("/etc/x", sudo=1), TypeError, "sudo must be a bool"),
    ("node.processes raw", lambda p: _w1(p).processes("kubelet", raw=1), TypeError, "raw must be a bool"),
    ("node.mounts raw", lambda p: _w1(p).mounts(raw=1), TypeError, "raw must be a bool"),
    ("node.filesystems raw", lambda p: _w1(p).filesystems(raw=1), TypeError, "raw must be a bool"),
    ("node.certificate raw", lambda p: _w1(p).certificate("/etc/a.crt", raw=1), TypeError, "raw must be a bool"),
    (
        "node.restore_file ignore_not_found",
        lambda p: _w1(p).restore_file("/etc/x", ignore_not_found=1),
        TypeError,
        "ignore_not_found must be a bool",
    ),
    ("netns.run check", lambda p: _w1(p).netns.run(["true"], check=1), TypeError, "check must be a bool"),
    ("netns.interfaces raw", lambda p: _w1(p).netns.interfaces(raw=1), TypeError, "raw must be a bool"),
    ("netns.routes raw", lambda p: _w1(p).netns.routes(raw=1), TypeError, "raw must be a bool"),
    ("netns.tc raw", lambda p: _w1(p).netns.tc("eth0", raw=1), TypeError, "raw must be a bool"),
    ("netns.nftables raw", lambda p: _w1(p).netns.nftables(raw=1), TypeError, "raw must be a bool"),
    ("interface.driver raw", lambda p: _eth(p).driver(raw=1), TypeError, "raw must"),
    ("interface.features raw", lambda p: _eth(p).features(raw=1), TypeError, "raw must be a bool"),
    ("interface.stats raw", lambda p: _eth(p).stats(raw=1), TypeError, "raw must be a bool"),
    ("journal.entries kernel", lambda p: _w1(p).journal.entries(kernel=1), TypeError, "kernel must be a bool"),
    ("journal.entries sudo", lambda p: _w1(p).journal.entries(sudo=0), TypeError, "sudo must be a bool"),
    ("journal.boots raw", lambda p: _w1(p).journal.boots(raw=1), TypeError, "raw must be a bool"),
    ("journal.kernel_problems sudo", lambda p: _w1(p).journal.kernel_problems(sudo=1), TypeError, "sudo must"),
    ("dpkg.packages raw", lambda p: _w1(p).dpkg.packages(raw=1), TypeError, "raw must be a bool"),
    ("dpkg.package raw", lambda p: _w1(p).dpkg.package("kubelet", raw=1), TypeError, "raw must be a bool"),
    ("dpkg.history raw", lambda p: _w1(p).dpkg.history(raw=1), TypeError, "raw must be a bool"),
    ("systemd.unit raw", lambda p: _w1(p).systemd.unit("kubelet.service", raw=1), TypeError, "raw must be a"),
    ("systemd.boot_timeline sudo", lambda p: _w1(p).systemd.boot_timeline(sudo=1), TypeError, "sudo must be a"),
    ("device.vfs raw", lambda p: _device(p).vfs(raw=1), TypeError, "raw must be a bool"),
    ("device.devlink_info raw", lambda p: _device(p).devlink_info(raw=1), TypeError, "raw must be a bool"),
    ("mlx.firmware raw", lambda p: Mlx(_w1(p), "0000:3b:00.0").firmware(raw=untyped(1)), TypeError, "raw must be a"),
    # the other values of the node modules (4a, 4e, 4f, 4h, 4i)
    ("node.file max_bytes", lambda p: _w1(p).file("/etc/x", max_bytes="1"), TypeError, "max_bytes must be an int"),
    ("node.file max_bytes bool", lambda p: _w1(p).file("/etc/x", max_bytes=True), TypeError, "max_bytes must"),
    ("node.file max_bytes 0", lambda p: _w1(p).file("/etc/x", max_bytes=0), InvalidValue, "max_bytes 0"),
    ("netns.run str", lambda p: _w1(p).netns.run("ls; id"), TypeError, "argv must be a list of str"),
    ("netns.run int", lambda p: _w1(p).netns.run(["ls", 1]), TypeError, "argv"),
    ("dpkg.history since", lambda p: _w1(p).dpkg.history(since="2026"), TypeError, "since must be a datetime"),
    ("reboot via", lambda p: _w1(p).reboot(via="ipmitool"), TypeError, "via must be a function"),
    ("reboot timeout", lambda p: _w1(p).reboot(timeout="soon"), InvalidValue, "not a duration"),
    ("journal.entries boot", lambda p: _w1(p).journal.entries(boot="-1"), TypeError, "boot must be an int"),
    ("journal.entries boot bool", lambda p: _w1(p).journal.entries(boot=True), TypeError, "boot must be an int"),
    ("journal.kernel_problems boot", lambda p: _w1(p).journal.kernel_problems(boot=1.0), TypeError, "boot must"),
    # the judges of a probe (4k)
    ("expect_loss str", lambda p: _probed(p).expect_loss("5"), TypeError, "below must be a number"),
    ("expect_loss 0", lambda p: _probed(p).expect_loss(0), InvalidValue, "below 0"),
    ("expect_loss 101", lambda p: _probed(p).expect_loss(101), InvalidValue, "below 101"),
    ("expect_loss NaN", lambda p: _probed(p).expect_loss(math.nan), InvalidValue, "NaN"),
    ("expect_latency bool", lambda p: _probed(p).expect_latency(True), TypeError, "max_below_ms must be a"),
    ("expect_latency -1", lambda p: _probed(p).expect_latency(-1), InvalidValue, "max_below_ms -1"),
    ("expect_mtu str", lambda p: _probed(p).expect_mtu("1500"), TypeError, "mtu must be an int"),
    ("expect_mtu float", lambda p: _probed(p).expect_mtu(1500.0), TypeError, "mtu must be an int"),
    ("expect_mtu 0", lambda p: _probed(p).expect_mtu(0), InvalidValue, "mtu 0"),
    ("expect_mtu 65536", lambda p: _probed(p).expect_mtu(65536), InvalidValue, "mtu 65536"),
    ("expect_path out", lambda p: _probed(p).expect_path(out=5), TypeError, "out must be a str"),
]


def _eth(p: Platform) -> Any:
    """The interface eth0 of w1. Nothing runs."""
    return Interface("eth0", "", None, 1500, True, [], "", None, _w1(p).netns)


def _device(p: Platform) -> Any:
    """A PF of w1. Nothing runs."""
    return Device(_w1(p), "0000:3b:00.0", "pci", "mlx5_core", "pf", 0)


def _probed(p: Platform) -> Any:
    """The result of a probe from w1 to 10.0.0.2. Nothing runs."""
    return ProbeResult(_w1(p).netns.probe("10.0.0.2"))


class CallerValueTest(unittest.TestCase):
    def test_a_wrong_value_raises_before_a_call(self) -> None:
        for name, call, error, message in CALLER_VALUES:
            fake = Fake()
            fake.answers["node_list"] = lambda **_: NODES
            platform = fake_platform(fake)
            with self.subTest(name):
                with self.assertRaisesRegex(error, message):
                    call(platform)
                self.assertEqual([m for m, _ in fake.calls if m != "node_list"], [])


class ConstructorTest(unittest.TestCase):
    def test_a_constructor_checks_its_values(self) -> None:
        rows: list[tuple[str, Callable[[], object], type[Exception], str]] = [
            (
                "Concourse timeout",
                lambda: untyped(Concourse)("http://ci", "u", "p", timeout="x"),
                InvalidValue,
                "duration",
            ),
            ("Concourse url", lambda: untyped(Concourse)(5, "u", "p"), TypeError, "url must be a str"),
            ("Image timeout", lambda: untyped(Image)("tool:1", timeout=-1), InvalidValue, "duration"),
            ("Image platform", lambda: untyped(Image)("tool:1", platform=None), TypeError, "platform must be a str"),
            ("Osb cert", lambda: untyped(Osb)("http://osb", cert=None), TypeError, "cert must be a str"),
            ("Ansible inventory", lambda: untyped(Ansible)(5), TypeError, "inventory must be a str"),
            ("Ansible limits", lambda: untyped(Ansible)("h.yaml", limits={}), TypeError, "limits must be a Limits"),
            ("Shields k8s", lambda: untyped(Shields)("k8s"), TypeError, "k8s must be a Kubernetes"),
            ("Kubernetes kubeconfig", lambda: untyped(Kubernetes)(5), TypeError, "kubeconfig must be a str"),
            ("Kubernetes limits", lambda: untyped(Kubernetes)("/x", limits={}), TypeError, "limits must be a Limits"),
        ]
        for name, call, error, message in rows:
            with self.subTest(name), self.assertRaisesRegex(error, message):
                call()

    def test_the_timeout_of_a_constructor_is_a_duration(self) -> None:
        self.assertEqual(Concourse("http://ci", "u", "p", timeout="1m").timeout, 60.0)
        self.assertEqual(Image("tool:1", timeout="2s").timeout, 2.0)
        self.assertEqual(Repository("http://repo", timeout="2m").timeout, 120.0)
        self.assertEqual(Package("/x.deb", timeout="5s").timeout, 5.0)

    def test_the_constructors_of_deb_check_their_values(self) -> None:
        # 4k: the old constructors kept each value as it came, and a later call failed in another place.
        rows: list[tuple[Callable[[], object], type[Exception], str]] = [
            (lambda: untyped(Repository)(5), TypeError, "url must be a str"),
            (lambda: untyped(Repository)("http://repo", suite=None), TypeError, "suite must be a str"),
            (lambda: Repository("http://repo", timeout="x"), InvalidValue, "not a duration"),
            (lambda: untyped(Package)(None), TypeError, "source must be a str"),
            (lambda: untyped(Package)("/x.deb", sha256=None), TypeError, "sha256 must be a str"),
            (lambda: Package("/x.deb", timeout=-1), InvalidValue, "give 0 or more"),
        ]
        for call, error, message in rows:
            with self.subTest(message), self.assertRaisesRegex(error, message):
                call()

    def test_a_build_and_an_attempt_are_counts(self) -> None:
        ci: Any = Concourse("http://127.0.0.1:1", "u", "p")
        rows: list[tuple[Callable[[], object], type[Exception], str]] = [
            (lambda: ci.build_log("p", "j", "12"), TypeError, "build must be an int"),
            (lambda: ci.build_log("p", "j", 0), InvalidValue, "build 0"),
            (lambda: ci.build_log_tail("p", "j", 1, attempt=-1), InvalidValue, "attempt -1"),
            (lambda: ci.build_log_lines("p", "j", 1, attempt="2"), TypeError, "attempt must be an int"),
            (lambda: ci.builds("p", "j", limit="5"), TypeError, "limit must be an int"),
            (lambda: ci.builds("p", "j", raw=1), TypeError, "raw must be a bool"),
        ]
        for call, error, message in rows:
            with self.subTest(message), self.assertRaisesRegex(error, message):
                call()


class AnsiblePlayTest(unittest.TestCase):
    def test_play_checks_its_values_before_it_runs(self) -> None:
        ansible: Any = Ansible("/nonexistent/hosts.yaml")
        rows: list[tuple[Callable[[], object], type[Exception], str]] = [
            (lambda: ansible.play("x.yml", limit=""), InvalidValue, 'limit is ""'),
            (lambda: ansible.play("x.yml", vars="x"), TypeError, "vars must be a mapping"),
            (lambda: ansible.play("x.yml", env={"A": 1}), TypeError, "a value of env must be a str"),
            (lambda: ansible.play(5), TypeError, "play must be a str"),
        ]
        for call, error, message in rows:
            with self.subTest(message), self.assertRaisesRegex(error, message):
                call()


# --- C4: each parameter of each public method, found by its type --------------------------------------------

# The wrong values of each kind of parameter (public_calls.kind_of). Each must raise TypeError that names the
# parameter, or InvalidValue, before anything goes out.
WRONG_VALUES: dict[str, tuple[Any, ...]] = {
    "bool": ("no", 1),
    "count": ("1", True, 1.5),
    "number": ("5", True),
    "datetime": ("2026",),
    "mapping": ("a=b",),
    "texts": ("str",),
    "function": (5,),
    "duration": ("x", -1),
    "filter": ("",),
}

# The parameters that do not follow the rule of their kind, and why: "Class.method.param", or "Class()" for each
# parameter of a constructor. Do not add a parameter here to hide a real violation: fix the code.
NOT_CHECKED: dict[str, str] = {
    "NetNS.run.stdin": 'the data for the stdin of the command, not a filter: "" is no data',
    "LogLines()": "Concourse.build_log_lines() makes it: a caller does not",
}


def wrong_cases() -> list[Any]:
    """A pytest param for each wrong value of each parameter of each public method and constructor. Raises
    nothing."""
    found = []
    for name in [*public_calls.public_names(), *public_calls.constructors()]:
        for p in public_calls.parameters(name):
            kind = public_calls.kind_of(name, p.name)
            values = list(WRONG_VALUES.get(kind, ()))
            if kind in ("mapping", "texts") and not public_calls.accepts_none(name, p.name):
                values.append(None)
            if f"{name}.{p.name}" in NOT_CHECKED or name in NOT_CHECKED:
                continue
            found += [pytest.param(name, p.name, v, id=f"{name}.{p.name}={v!r}") for v in values]
    return found


@pytest.mark.parametrize(("name", "param", "value"), wrong_cases())
def test_a_wrong_value_raises_before_a_call(name: str, param: str, value: Any) -> None:
    done = public_calls.attempt(name, {param: value})
    # The data of from_raw() comes from a source: a wrong form of it raises JSONError, as a wrong output does.
    refusals = (
        (TypeError, InvalidValue, JSONError)
        if name.endswith(".from_raw") and param != "raw"
        else (TypeError, InvalidValue)
    )
    assert isinstance(done.error, refusals), f"{name}({param}={value!r}): {done.error!r}"
    if isinstance(done.error, TypeError):
        assert f"{param} must be" in str(done.error), f"the TypeError does not name {param}: {done.error}"
    assert not done.calls, f"{name}({param}={value!r}) goes out: {done.calls}"


def test_the_harness_can_call_each_method_with_a_checked_parameter() -> None:
    """Each public method with a parameter of a checked kind has an object and valid values in public_calls,
    so its cases run. A new method needs them."""
    missing = []
    for name in [*public_calls.public_names(), *public_calls.constructors()]:
        if not any(public_calls.kind_of(name, p.name) for p in public_calls.parameters(name)):
            continue
        done = public_calls.attempt(name, {})
        if (
            isinstance(done.error, (KeyError, StopIteration))
            or isinstance(done.error, TypeError)
            and "argument" in str(done.error)
        ):
            missing.append(f"{name}: {done.error!r}")
    assert not missing, f"add a receiver or a value to tests/public_calls.py: {missing}"


def test_not_checked_has_only_real_parameters() -> None:
    names = {f"{n}.{p.name}" for n in public_calls.public_names() for p in public_calls.parameters(n)}
    names |= set(public_calls.constructors())
    assert sorted(set(NOT_CHECKED) - names) == []


SELECTORS = ("label_selector", "field_selector")


def selector_targets() -> list[tuple[str, str, str]]:
    """The (method, parameter, valid value) of each parameter that goes into a label or a field selector of a
    list call. The test finds them: it calls each method that calls the Kubernetes API with the valid value, and
    looks for the value in the selectors that go out. Raises nothing."""
    found = []
    for name in public_calls.public_names():
        first = public_calls.attempt(name, {})
        if not first.calls or not first.calls[0][0].startswith("k8s_"):
            continue
        for p in public_calls.parameters(name):
            if p.name in SELECTORS or p.name not in public_calls.VALUES:
                continue
            value = public_calls.VALUES[p.name]
            if not isinstance(value, str):
                continue
            given = {
                p.name: value,
                **({"timeout": 0} if "timeout" in {q.name for q in public_calls.parameters(name)} else {}),
            }
            done = public_calls.attempt(name, given, stop=False)
            if any(value in str(c.get(s) or "") for m, c in done.calls if m == "k8s_list" for s in SELECTORS):
                found.append((name, p.name, value))
    return found


SELECTOR_TARGETS = selector_targets()


def unescaped(text: str, char: str) -> int:
    """The count of the char in the text without a backslash before it. Raises nothing."""
    return len(re.findall(rf"(?<!\\){re.escape(char)}", text))


def test_selector_targets_are_found() -> None:
    names = {f"{n}.{p}" for n, p, _ in SELECTOR_TARGETS}
    assert {"Kubernetes.pods.node", "Kubernetes.events.object_name", "Wait.pods_ready.node"} <= names, names


@pytest.mark.parametrize(
    ("name", "param", "value", "extra"),
    [pytest.param(n, p, v, x, id=f"{n}.{p}{x}") for n, p, v in SELECTOR_TARGETS for x in (",a=b", "=b")],
)
def test_a_value_cannot_add_a_term_to_a_selector(name: str, param: str, value: str, extra: str) -> None:
    done = public_calls.attempt(name, {param: value + extra})
    if isinstance(done.error, InvalidValue):
        assert not done.calls, f"{name}({param}={value + extra!r}) goes out: {done.calls}"
        return
    base = public_calls.attempt(name, {param: value})
    for (_, params), (_, base_params) in zip(done.calls, base.calls, strict=True):
        for s in SELECTORS:
            text, base_text = str(params.get(s) or ""), str(base_params.get(s) or "")
            for char in ",=":
                assert unescaped(text, char) == unescaped(base_text, char), f"{name}: {s} {text!r}"


# --- C9: one form for each duration -------------------------------------------------------------------------

DURATION_NAMES = frozenset({"timeout", "interval", "grace", "wait", "report_every"})

# The parameters named as a duration that are not a Duration, and why.
NOT_A_DURATION = {
    "LogLines().timeout": "Concourse.build_log_lines() gives the seconds of the checked timeout of the Concourse",
}


def duration_params() -> list[tuple[str, str]]:
    """Each (method, parameter) with a Duration type or a name of a duration (timeout, interval, grace, wait,
    report_every). Raises nothing."""
    names = [*public_calls.public_names(), *public_calls.constructors()]
    return [
        (n, p.name)
        for n in names
        for p in public_calls.parameters(n)
        if (p.name in DURATION_NAMES or public_calls.kind_of(n, p.name) == "duration")
        and f"{n}.{p.name}" not in NOT_A_DURATION
    ]


def test_each_duration_parameter_takes_a_duration() -> None:
    wrong = [f"{n}.{p}" for n, p in duration_params() if public_calls.kind_of(n, p) != "duration"]
    assert wrong == [], f"give each duration the type Duration (str | int | float): {wrong}"
    real = {f"{n}.{p.name}" for n in public_calls.constructors() for p in public_calls.parameters(n)}
    assert sorted(set(NOT_A_DURATION) - real) == []


@pytest.mark.parametrize(("name", "param"), duration_params())
def test_a_duration_takes_a_text_and_seconds(name: str, param: str) -> None:
    # A grace period goes to crictl as whole seconds: a fraction is InvalidValue.
    good = ("1m", 1) if param == "grace" else ("1m", 0.5)
    for value in good:
        done = public_calls.attempt(name, {param: value})
        assert not isinstance(done.error, (InvalidValue, TypeError)), f"{name}({param}={value!r}): {done.error!r}"
    bad = ("x", -1, 0.5) if param == "grace" else ("x", -1)
    for value in bad:
        done = public_calls.attempt(name, {param: value})
        assert isinstance(done.error, InvalidValue), f"{name}({param}={value!r}): {done.error!r}"
        assert not done.calls, f"{name}({param}={value!r}) goes out: {done.calls}"
