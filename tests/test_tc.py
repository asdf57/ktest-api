"""Qdisc and TcFilter read the JSON of tc. The text is real output of tc 6.x on kind."""

import json
import unittest

from ktest_api import JSONError
from ktest_api.net import parse_filter, parse_qdisc

QDISCS = (
    '[{"kind":"noqueue","handle":"0:","root":true,"refcnt":2,"options":{},"bytes":0,"packets":0,"drops":0,'
    '"overlimits":0,"requeues":0,"backlog":0,"qlen":0},{"kind":"clsact","handle":"ffff:","parent":"ffff:fff1",'
    '"options":{},"bytes":0,"packets":0,"drops":0,"overlimits":0,"requeues":0,"backlog":0,"qlen":0}]'
)
FILTER = (
    '{"protocol":"ip","pref":49152,"kind":"flower","chain":0,"options":{"handle":1,"keys":{"eth_type":"ipv4",'
    '"ip_proto":"icmp"},"not_in_hw":true,"actions":[{"order":1,"kind":"gact","control_action":{"type":"pass"},'
    '"index":1,"ref":1,"bind":1,"stats":{"bytes":84,"packets":3,"drops":0}}]}}'
)


class TcTest(unittest.TestCase):
    def test_qdiscs(self) -> None:
        root, clsact = (parse_qdisc(q) for q in json.loads(QDISCS))
        self.assertEqual((root.kind, root.parent), ("noqueue", "root"))
        self.assertEqual((clsact.kind, clsact.handle, clsact.parent), ("clsact", "ffff:", "ffff:fff1"))

    def test_a_flower_filter(self) -> None:
        f = parse_filter(json.loads(FILTER), "ingress")
        self.assertEqual(
            (f.direction, f.kind, f.protocol, f.pref, f.handle, f.in_hw), ("ingress", "flower", "ip", 49152, 1, False)
        )
        self.assertEqual(f.options["keys"]["ip_proto"], "icmp")
        self.assertEqual([(a.kind, a.packets, a.bytes) for a in f.actions], [("gact", 3, 84)])

    def test_an_old_tc_with_fewer_fields(self) -> None:
        f = parse_filter({"kind": "u32", "options": {"in_hw": True}}, "egress")
        self.assertEqual((f.pref, f.chain, f.handle, f.in_hw, f.actions), (0, 0, None, True, []))

    def test_options_that_are_not_an_object_raise_json_error(self) -> None:
        with self.assertRaisesRegex(JSONError, "options is not a dict"):
            parse_qdisc({"kind": "netem", "options": "delay 10ms"})
        with self.assertRaisesRegex(JSONError, "options is not a dict"):
            parse_filter({"kind": "u32", "options": ["x"]}, "egress")


if __name__ == "__main__":
    unittest.main()
