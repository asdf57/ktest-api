"""Tests for Endpoint.interface(). The method finds one interface by its name in the output of ip -j -d addr."""

import json
import unittest
from typing import override

from ktest_api._json import Json
from ktest_api.net import Endpoint

IP_ADDR = [
    {
        "ifname": "lo",
        "mtu": 65536,
        "flags": ["LOOPBACK", "UP"],
        "addr_info": [{"family": "inet", "local": "127.0.0.1"}],
    },
    {"ifname": "eth0", "mtu": 1450, "flags": ["UP"], "addr_info": [{"family": "inet", "local": "10.244.1.5"}]},
]


class _Result:
    def __init__(self, stdout: str) -> None:
        self.stdout = stdout

    def json_list(self) -> list[Json]:
        return [Json(i) for i in json.loads(self.stdout)]


class _Pod(Endpoint):
    @override
    def run(self, cmd, sudo=False, timeout=60, stdin=None, check=True):  # type: ignore[override]
        return _Result(json.dumps(IP_ADDR))

    @property
    @override
    def host(self) -> str:
        return "w1"

    @property
    @override
    def label(self) -> str:
        return "ns/pod"


class TestInterface(unittest.TestCase):
    def test_the_named_interface(self) -> None:
        eth0 = _Pod().interface("eth0")
        assert eth0 is not None
        self.assertEqual((eth0.name, eth0.mtu, eth0.up, eth0.addresses), ("eth0", 1450, True, ["10.244.1.5"]))

    def test_none_when_the_interface_does_not_exist(self) -> None:
        self.assertIsNone(_Pod().interface("flannel.1"))


if __name__ == "__main__":
    unittest.main()
