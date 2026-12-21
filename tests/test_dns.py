"""Tests for NetNS.dns(): the exact dig command, the DNS server of the pod, and the answer of the output of
dig +yaml. The fixtures are the output of dig 9.20 in a pod of the kind cluster."""

import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from ktest_api import CommandFailed, InvalidValue, JSONError, NotFound, Result
from ktest_api.cri import Inspect, Sandbox
from ktest_api.net import NetNS

FIXTURES = Path(__file__).parent / "fixtures" / "node"
DNS_CONFIG = {"info": {"config": {"dns_config": {"servers": ["10.96.0.10"], "searches": ["svc.cluster.local"]}}}}
NAME = "kubernetes.default.svc.cluster.local"


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text()


class _Cri:
    """The container runtime of a fake node: one ready sandbox, and its crictl inspectp."""

    def __init__(self, raw: dict[str, Any]) -> None:
        self.raw = raw

    def sandbox(self, _pod: object) -> Sandbox:
        return Sandbox("sb1", "a", "demo", "uid-1", "ready", 0.0, 0, {}, {}, None, {})

    def inspect(self, _item: object, raw: bool = False) -> Inspect:
        return Inspect("sb1", "ready", 4242, raw=self.raw if raw else None)


class _Node:
    """A node: its run() records the command and gives one fixed result."""

    def __init__(self, result: Result, raw: dict[str, Any] | None = None) -> None:
        self.name = "w1"
        self.result = result
        self.cri = _Cri(DNS_CONFIG if raw is None else raw)
        self.calls: list[tuple[object, bool]] = []

    def run(self, cmd: object, sudo: bool = False, **_: object) -> Result:
        self.calls.append((cmd, sudo))
        return self.result


def pod_netns(node: _Node) -> NetNS:
    return NetNS(node, SimpleNamespace(label="demo/a"))  # ty: ignore[invalid-argument-type]  # a fake node and pod


def host_netns(node: _Node) -> NetNS:
    return NetNS(node)  # ty: ignore[invalid-argument-type]  # a fake node


class TestCommand(unittest.TestCase):
    def test_a_pod_asks_its_own_dns_server_under_sudo(self) -> None:
        node = _Node(Result(0, fixture("dig-a-kind.yaml"), "", 0.1))
        pod_netns(node).dns(NAME)
        dig = ["dig", "+yaml", "+time=2", "+tries=2", "-t", "A", "@10.96.0.10", NAME]
        self.assertEqual(node.calls, [(["nsenter", "--net=/proc/4242/ns/net", "--", *dig], True)])

    def test_the_server_of_the_caller(self) -> None:
        node = _Node(Result(0, fixture("dig-a-kind.yaml"), "", 0.1), raw={})
        pod_netns(node).dns(NAME, "AAAA", server="fd00::0001")
        cmd = node.calls[0][0]
        assert isinstance(cmd, list)
        self.assertEqual(cmd[-4:], ["-t", "AAAA", "@fd00::1", NAME])

    def test_the_host_uses_resolv_conf_of_the_node_without_sudo(self) -> None:
        node = _Node(Result(0, fixture("dig-a-kind.yaml"), "", 0.1))
        host_netns(node).dns(NAME)
        self.assertEqual(node.calls, [(["dig", "+yaml", "+time=2", "+tries=2", "-t", "A", NAME], False)])

    def test_bad_values_send_nothing(self) -> None:
        node = _Node(Result(0, "", "", 0.1))
        for call in (
            lambda: pod_netns(node).dns("a;b"),
            lambda: pod_netns(node).dns("-x"),
            lambda: pod_netns(node).dns(NAME, "MX"),  # ty: ignore[invalid-argument-type]  # a wrong type
            lambda: pod_netns(node).dns(NAME, server="10.96.0.300"),
        ):
            with self.assertRaises(InvalidValue):
                call()
        self.assertEqual(node.calls, [])

    def test_a_pod_without_a_dns_server(self) -> None:
        node = _Node(Result(0, "", "", 0.1), raw={"info": {"config": {}}})
        with self.assertRaisesRegex(NotFound, "demo/a: crictl inspectp gives no DNS server for sandbox sb1"):
            pod_netns(node).dns(NAME)


class TestAnswer(unittest.TestCase):
    def test_a_record(self) -> None:
        found = pod_netns(_Node(Result(0, fixture("dig-a-kind.yaml"), "", 0.1))).dns(NAME)
        self.assertEqual((found.name, found.type, found.server, found.rcode), (NAME, "A", "10.96.0.10", "NOERROR"))
        self.assertEqual(found.answers, ["10.96.0.1"])
        self.assertIsNotNone(found.time_ms)

    def test_nxdomain_is_an_answer(self) -> None:
        found = pod_netns(_Node(Result(0, fixture("dig-nxdomain-kind.yaml"), "", 0.1))).dns("nothere.default")
        self.assertEqual((found.rcode, found.answers), ("NXDOMAIN", []))

    def test_srv_record(self) -> None:
        name = "_https._tcp.kubernetes.default.svc.cluster.local"
        found = pod_netns(_Node(Result(0, fixture("dig-srv-kind.yaml"), "", 0.1))).dns(name, "SRV")
        self.assertEqual(found.answers, ["0 100 443 kubernetes.default.svc.cluster.local."])

    def test_no_reply_is_a_timeout(self) -> None:
        found = pod_netns(_Node(Result(9, fixture("dig-timeout-kind.yaml"), "", 4.0))).dns(NAME, server="10.96.0.99")
        self.assertEqual((found.server, found.rcode, found.answers, found.time_ms), ("10.96.0.99", "timeout", [], None))

    def test_dig_not_installed(self) -> None:
        missing = Result(127, "", "nsenter: failed to execute dig: No such file or directory", 0.1)
        with self.assertRaisesRegex(CommandFailed, "dig is not installed on w1: install bind9-dnsutils"):
            pod_netns(_Node(missing)).dns(NAME)

    def test_another_failure_of_dig(self) -> None:
        with self.assertRaisesRegex(CommandFailed, "exited 10: boom"):
            pod_netns(_Node(Result(10, "", "boom", 0.1))).dns(NAME)

    def test_output_with_no_reply(self) -> None:
        for out in ("not: [yaml", "- type: DIG_ERROR\n", "[]"):
            with self.assertRaises(JSONError):
                pod_netns(_Node(Result(0, out, "", 0.1))).dns(NAME)
