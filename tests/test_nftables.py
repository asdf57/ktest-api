"""netns.nftables() against the ruleset of a kind node (Kubernetes 1.37, iptables-nft) and of beelink (no
nftables rules: Kubernetes 1.23 with iptables-legacy)."""

import json
from pathlib import Path
from typing import Any, override

from _fake import SDKTestCase

from ktest_api import NftChain, NftRuleset, Result
from ktest_api._inventory import Node as SiteNode

NODES = [SiteNode("w1", "10.0.0.1", in_cluster=True)]
FIXTURES = Path(__file__).parent / "fixtures"


RANGE = {"range": [1, 9]}


def ruleset(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text())


class NftablesTest(SDKTestCase):
    @override
    def setUp(self) -> None:
        super().setUp()
        self.answer("node_list", NODES)

    def test_the_exact_command_runs_under_sudo(self) -> None:
        self.answer("exec", lambda **_: Result(0, json.dumps(ruleset("beelink/nft.json")), "", 0.0))
        found = self.node_named("w1").netns.nftables()
        self.assertEqual((found.tables, found.chains, found.rules), ([], [], []))
        sent = [(c["cmd"], c["sudo"]) for m, c in self.calls if m == "exec"]
        self.assertEqual(sent, [(["nft", "-j", "list", "ruleset"], True)])

    def test_the_ruleset_of_kind(self) -> None:
        found = NftRuleset.from_raw(ruleset("node/nft-kind-1.37.json"))
        self.assertEqual((len(found.tables), len(found.chains), len(found.rules)), (7, 67, 111))
        self.assertEqual([t.family for t in found.tables], ["ip", "ip6", "ip", "ip6", "ip", "ip6", "inet"])
        self.assertEqual(
            found.chains[0], NftChain("ip", "nat", "PREROUTING", 1, "nat", "prerouting", -100, "accept", 3)
        )
        regular = next(c for c in found.chains if c.name == "DOCKER_OUTPUT")
        self.assertEqual((regular.type, regular.hook, regular.priority, regular.policy), ("", "", None, ""))
        self.assertEqual(sum(c.rule_count for c in found.chains), len(found.rules))
        rule = next(r for r in found.rules if r.handle == 8)
        self.assertEqual(rule.expr, "ip daddr 172.22.0.1 counter jump DOCKER_OUTPUT")
        self.assertEqual((rule.packets, rule.bytes), (2, 169))
        drop = next(r for r in found.rules if r.handle == 9018213)
        self.assertTrue(drop.expr.startswith("ip saddr != 127.0.0.0/8 ip daddr 127.0.0.0/8 xt match comment"))
        queue = next(r for r in found.rules if r.chain == "postrouting" and r.handle == 12)
        self.assertEqual((queue.expr, queue.packets), ("ip saddr @podips-v4 queue", None))

    def test_the_short_text_of_other_expressions(self) -> None:
        exprs = [
            {"match": {"op": "in", "left": {"ct": {"key": "state"}}, "right": ["established", "related"]}},
            {"match": {"op": "==", "left": {"meta": {"key": "l4proto"}}, "right": {"set": ["tcp", "udp"]}}},
            {"match": {"op": "==", "left": {"payload": {"protocol": "tcp", "field": "dport"}}, "right": RANGE}},
            {"mangle": {"key": {"meta": {"key": "mark"}}, "value": 16384}},
            {"goto": {"target": "X"}},
            {"snat": {"addr": "10.0.0.1"}},
            {"accept": None},
        ]
        rule = {"family": "inet", "table": "t", "chain": "c", "handle": 1, "expr": exprs, "comment": "a note"}
        found = NftRuleset.from_raw({"nftables": [{"rule": rule}]}).rules[0]
        expected = (
            "ct state { established, related } meta l4proto { tcp, udp } tcp dport 1-9 meta mark set 16384 "
            'goto X snat {"addr":"10.0.0.1"} accept'
        )
        self.assertEqual(found.expr, expected)
        self.assertEqual((found.packets, found.comment), (None, "a note"))
