"""Interface.stats(): the counters of the kernel and of the driver of beelink (Debian, kernel 6.1): enp1s0
(r8169) and flannel.1 (vxlan: ethtool has no counters)."""

from pathlib import Path
from typing import Any, override

from _fake import SDKTestCase

from ktest_api import Result
from ktest_api._inventory import Node as SiteNode

NODES = [SiteNode("w1", "10.0.0.1", in_cluster=True)]
BEELINK = Path(__file__).parent / "fixtures" / "beelink"
ADDR = '[{"ifname": "enp1s0", "mtu": 1500, "addr_info": []}, {"ifname": "flannel.1", "mtu": 1450, "addr_info": []}]'


def text(name: str) -> str:
    return (BEELINK / name).read_text()


class LinkStatsTest(SDKTestCase):
    @override
    def setUp(self) -> None:
        super().setUp()
        self.answer("node_list", NODES)

    def exec_answer(self, **params: Any) -> Result:
        cmd = params["cmd"]
        if cmd[:4] == ["ip", "-j", "-d", "addr"]:
            return Result(0, ADDR, "", 0.0)
        if cmd[:3] == ["ip", "-j", "-s"]:
            return Result(0, text(f"link-stats-{cmd[-1].removesuffix('.1')}.json"), "", 0.0)
        if cmd[-1] == "enp1s0":
            return Result(0, text("ethtool-S-enp1s0.txt"), "", 0.0)
        return Result(94, "", "no stats available\n", 0.0)

    def test_the_counters_of_a_nic(self) -> None:
        self.answer("exec", self.exec_answer)
        eth = self.node_named("w1").netns.interface("enp1s0")
        assert eth is not None
        stats = eth.stats()
        self.assertEqual(
            (stats.name, stats.kernel["rx_bytes"], stats.kernel["tx_carrier_changes"]), ("enp1s0", 1223466811, 2)
        )
        self.assertEqual(stats.kernel["rx_missed_errors"], 0)
        assert stats.driver is not None
        self.assertEqual((stats.driver["rx_missed"], stats.driver["unicast"]), (0, 1218276))
        sent = [(c["cmd"], c["sudo"]) for m, c in self.calls if m == "exec"][1:]
        self.assertEqual(
            sent,
            [(["ip", "-j", "-s", "-s", "link", "show", "dev", "enp1s0"], False), (["ethtool", "-S", "enp1s0"], False)],
        )

    def test_a_vxlan_interface_has_no_driver_counters(self) -> None:
        self.answer("exec", self.exec_answer)
        flannel = self.node_named("w1").netns.interface("flannel.1")
        assert flannel is not None
        stats = flannel.stats()
        self.assertEqual((stats.kernel["tx_dropped"], stats.driver), (19, None))
