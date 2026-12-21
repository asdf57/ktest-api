"""The type checks of the values of the caller that tests/input_cases.py does not cover: a value of a wrong
type raises TypeError that names the parameter, and nothing runs. A wrong value raises InvalidValue."""

import math
import unittest
from typing import Any, override

from _fake import SDKTestCase

from ktest_api import InvalidValue, Limits, _values, seconds
from ktest_api._inventory import Node as SiteNode
from ktest_api._json import plain
from ktest_api.osb import Osb
from ktest_api.registry import Image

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
