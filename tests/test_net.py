"""Tests for NetNS: interface() finds one interface by its name in the output of ip -j -d addr, and a
probe reads its capture."""

import json
import unittest

from ktest_api import Result
from ktest_api.net import NetNS, Probe, ProbeResult, Target

IP_ADDR = [
    {
        "ifname": "lo",
        "mtu": 65536,
        "flags": ["LOOPBACK", "UP"],
        "addr_info": [{"family": "inet", "local": "127.0.0.1"}],
    },
    {"ifname": "eth0", "mtu": 1450, "flags": ["UP"], "addr_info": [{"family": "inet", "local": "10.244.1.5"}]},
]


class _Node:
    """A node for a NetNS: its run() gives one fixed result."""

    def __init__(self, name: str, result: Result) -> None:
        self.name = name
        self.result = result

    def run(self, *_: object, **__: object) -> Result:
        return self.result


def _netns(name: str, result: Result, label: str) -> NetNS:
    return NetNS(_Node(name, result), label=label)  # ty: ignore[invalid-argument-type]  # a fake node


def _pod() -> NetNS:
    return _netns("w1", Result(0, json.dumps(IP_ADDR), "", 0.0), "ns/pod")


class TestInterface(unittest.TestCase):
    def test_the_named_interface(self) -> None:
        eth0 = _pod().interface("eth0")
        assert eth0 is not None
        self.assertEqual((eth0.name, eth0.mtu, eth0.up, eth0.addresses), ("eth0", 1450, True, ["10.244.1.5"]))

    def test_none_when_the_interface_does_not_exist(self) -> None:
        self.assertIsNone(_pod().interface("flannel.1"))


def capture(result: Result) -> ProbeResult:
    probe = ProbeResult(Probe(_pod(), Target(_netns("w2", result, "ns/b"), "10.244.2.7")))
    probe._watch_arrivals()  # pylint: disable=protected-access
    return probe


class TestArrivals(unittest.TestCase):
    def test_each_line_has_its_interface(self) -> None:
        out = (
            "eth0 tcpdump: verbose output suppressed, use -v[v]... for full protocol decode\n"
            "eth0 listening on eth0, link-type EN10MB (Ethernet), snapshot length 262144 bytes\n"
            "eth0 16:50:01.123456 IP 10.244.1.5 > 10.244.2.7: ICMP echo request, id 1, seq 1, length 64\n"
            "eth0 1 packet captured\n"
            "lo 0 packets captured\n"
        )
        probe = capture(Result(0, out, "", 1.0))
        self.assertEqual([(a.interface, a.source_address) for a in probe.arrivals], [("eth0", "10.244.1.5")])
        self.assertEqual(probe.errors, [])
        self.assertTrue(probe.expect_path(arrives_on="eth0").ok)

    def test_the_path_check_tells_why_it_saw_nothing(self) -> None:
        for result, why in (
            (Result(0, "tcpdump is not installed\n", "", 0.1), "tcpdump on w2: tcpdump is not installed"),
            (Result(1, "", "nsenter: cannot open /proc/0/ns/net\n", 0.1), "nsenter: cannot open"),
        ):
            check = capture(result).expect_path(arrives_on="eth0")
            self.assertFalse(check.ok)
            self.assertIn(why, json.dumps(check.evidence))


if __name__ == "__main__":
    unittest.main()
