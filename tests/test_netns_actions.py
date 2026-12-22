"""The actions of a network namespace: add_vlan(), add_address(), set_link() and add_route(), against the fake
node."""

import json
from typing import Any, override

from _fake import SDKTestCase, fake_platform

from ktest_api import CommandFailed, InvalidValue, Limits, NotFound, Refused, Result
from ktest_api._inventory import Node as SiteNode

NODES = [SiteNode("w1", "10.0.0.1", in_cluster=True)]
IP_ADDR = json.dumps([{"ifname": "eth0", "mtu": 1500, "flags": ["BROADCAST"], "addr_info": []}])
VLAN = {"ifname": "eth0.100", "link": "eth0", "mtu": 1500, "linkinfo": {"info_kind": "vlan", "info_data": {"id": 100}}}
WITH_ADDRESS = json.dumps(
    [{"ifname": "eth0", "mtu": 1500, "addr_info": [{"local": "10.0.0.5", "prefixlen": 24, "scope": "global"}]}]
)
ROUTES = json.dumps(
    [
        {"dst": "10.9.0.0/16", "gateway": "10.0.0.1", "dev": "eth0"},
        {"dst": "10.0.0.5", "dev": "eth0", "scope": "link"},
        {"dst": "10.8.0.0/16", "dev": "eth0", "metric": 100},
    ]
)
NO_DEVICE = Result(1, "", 'Cannot find device "nosuch"\n', 0.0)
EXISTS = Result(2, "", "RTNETLINK answers: File exists\n", 0.0)


def ok(stdout: str = "") -> Result:
    return Result(0, stdout, "", 0.0)


class NetnsActionTest(SDKTestCase):
    @override
    def setUp(self) -> None:
        super().setUp()
        self.answer("node_list", NODES)

    def changes(self) -> list[Any]:
        return [c["cmd"] for m, c in self.calls if m == "exec" and c["cmd"][1] != "-j"]

    def execs(self) -> list[Any]:
        return [c for m, c in self.calls if m == "exec"]

    def test_add_vlan_and_undo(self) -> None:
        handle = self.node_named("w1").netns.add_vlan("eth0", 100, "eth0.100")
        handle.undo()
        handle.undo()  # a second undo does nothing
        self.assertEqual(
            self.changes(),
            [
                ["ip", "link", "add", "link", "eth0", "name", "eth0.100", "type", "vlan", "id", "100"],
                ["ip", "link", "delete", "dev", "eth0.100"],
            ],
        )
        self.assertTrue(all(c["sudo"] for c in self.execs() if c["cmd"][1] != "-j"))

    def test_add_vlan_that_exists_changes_nothing(self) -> None:
        self.answer("exec", lambda cmd=("", ""), **_: ok(json.dumps([VLAN])) if cmd[1] == "-j" else EXISTS)
        netns = self.node_named("w1").netns
        netns.add_vlan("eth0", 100, "eth0.100").undo()
        self.assertEqual(self.changes(), [])
        for parent, vlan_id in (("eth0", 200), ("eth1", 100)):  # another VLAN in the way: ip fails
            with self.subTest(parent=parent, vlan_id=vlan_id), self.assertRaisesRegex(CommandFailed, "File exists"):
                netns.add_vlan(parent, vlan_id, "eth0.100")

    def test_add_vlan_with_a_name_that_exists_raises_command_failed(self) -> None:
        self.answer("exec", EXISTS)
        with self.assertRaisesRegex(CommandFailed, "File exists"):
            self.node_named("w1").netns.add_vlan("eth0", 100, "eth0.100")

    def test_add_vlan_on_a_missing_parent_raises_not_found(self) -> None:
        self.answer("exec", lambda cmd=("", ""), **_: ok() if cmd[1] == "-j" else NO_DEVICE)
        with self.assertRaises(NotFound):
            self.node_named("w1").netns.add_vlan("nosuch", 100, "nosuch.100")

    def test_add_address_and_undo_delete_that_address_only(self) -> None:
        handle = self.node_named("w1").netns.add_address("eth0", "10.0.0.5/24")
        handle.undo()
        self.assertEqual(
            self.changes(),
            [["ip", "addr", "add", "10.0.0.5/24", "dev", "eth0"], ["ip", "addr", "del", "10.0.0.5/24", "dev", "eth0"]],
        )

    def test_add_address_that_exists_changes_nothing(self) -> None:
        self.answer("exec", lambda cmd=("", ""), **_: ok(WITH_ADDRESS) if cmd[1] == "-j" else ok())
        netns = self.node_named("w1").netns
        netns.add_address("eth0", "10.0.0.5/24").undo()
        self.assertEqual(self.changes(), [])
        netns.add_address("eth0", "10.0.0.5/16")  # another prefix length: ip runs, and the kernel decides
        self.assertEqual(self.changes(), [["ip", "addr", "add", "10.0.0.5/16", "dev", "eth0"]])

    def test_add_address_gives_the_normal_form(self) -> None:
        self.node_named("w1").netns.add_address("eth0", "fd00:0::5/64")
        self.assertEqual(self.changes(), [["ip", "addr", "add", "fd00::5/64", "dev", "eth0"]])

    def test_set_link_reads_the_old_state_and_undo_sets_it(self) -> None:
        self.answer("exec", lambda cmd=(), **_: ok(IP_ADDR) if cmd[:3] == ["ip", "-j", "-d"] else ok())
        handle = self.node_named("w1").netns.set_link("eth0", up=True)
        handle.undo()
        self.assertEqual(
            self.changes(), [["ip", "link", "set", "dev", "eth0", "up"], ["ip", "link", "set", "dev", "eth0", "down"]]
        )

    def test_set_link_to_its_state_changes_nothing(self) -> None:
        self.answer("exec", ok(IP_ADDR))
        self.node_named("w1").netns.set_link("eth0", up=False).undo()
        self.assertEqual(self.changes(), [])

    def test_set_link_of_a_missing_interface_raises_not_found_and_changes_nothing(self) -> None:
        self.answer("exec", ok(IP_ADDR))
        with self.assertRaises(NotFound):
            self.node_named("w1").netns.set_link("nosuch", up=False)
        self.assertEqual(self.changes(), [])

    def test_add_route_and_undo(self) -> None:
        handle = self.node_named("w1").netns.add_route("10.9.0.0/16", via="10.0.0.1", dev="eth0")
        handle.undo()
        spec = ["10.9.0.0/16", "via", "10.0.0.1", "dev", "eth0"]
        self.assertEqual(self.changes(), [["ip", "-4", "route", "add", *spec], ["ip", "-4", "route", "del", *spec]])

    def test_add_route_that_exists_changes_nothing(self) -> None:
        self.answer("exec", lambda cmd=("", ""), **_: ok(ROUTES) if cmd[1] == "-j" else ok())
        netns = self.node_named("w1").netns
        netns.add_route("10.9.0.0/16", via="10.0.0.1", dev="eth0").undo()
        netns.add_route("10.9.0.0/16", via="10.0.0.1").undo()  # no dev: each interface
        netns.add_route("10.0.0.5", dev="eth0").undo()  # ip shows a /32 prefix with no length
        self.assertEqual(self.changes(), [])

    def test_add_route_with_another_route_in_the_way_runs_ip(self) -> None:
        self.answer("exec", lambda cmd=("", ""), **_: ok(ROUTES) if cmd[1] == "-j" else EXISTS)
        netns = self.node_named("w1").netns
        for call in (
            lambda: netns.add_route("10.9.0.0/16", via="10.0.0.2"),  # another gateway
            lambda: netns.add_route("10.9.0.0/16", dev="eth0"),  # no gateway
            lambda: netns.add_route("10.0.0.5", dev="eth1"),  # another interface
        ):
            with self.assertRaisesRegex(CommandFailed, "File exists"):
                call()
        self.answer("exec", lambda cmd=("", ""), **_: ok(ROUTES) if cmd[1] == "-j" else ok())
        netns.add_route("10.8.0.0/16", dev="eth0")  # the route in the table has a metric: another route
        self.assertEqual(self.changes()[-1], ["ip", "-4", "route", "add", "10.8.0.0/16", "dev", "eth0"])

    def test_add_route_forms(self) -> None:
        netns = self.node_named("w1").netns
        netns.add_route("default", via="10.0.0.1")
        netns.add_route("10.0.0.5", dev="eth0")
        self.assertEqual(
            self.changes(),
            [
                ["ip", "-4", "route", "add", "default", "via", "10.0.0.1"],
                ["ip", "-4", "route", "add", "10.0.0.5/32", "dev", "eth0"],
            ],
        )

    def test_each_value_is_checked_before_a_command(self) -> None:
        netns: Any = self.node_named("w1").netns  # Any: the test gives values of a wrong type
        rows: list[tuple[Any, type[Exception]]] = [
            (lambda: netns.add_vlan("eth0", 4095, "v"), InvalidValue),
            (lambda: netns.add_vlan("eth0", "100", "v"), TypeError),
            (lambda: netns.add_vlan("-eth0", 100, "v"), InvalidValue),
            (lambda: netns.add_vlan("eth0", 100, "a/b"), InvalidValue),
            (lambda: netns.add_address("eth0", "10.0.0.5"), InvalidValue),
            (lambda: netns.add_address("eth0", "10.0.0.500/24"), InvalidValue),
            (lambda: netns.set_link("eth0", up="yes"), TypeError),
            (lambda: netns.add_route("10.0.0.0/24"), InvalidValue),
            (lambda: netns.add_route("10.0.0.1/24", dev="eth0"), InvalidValue),
            (lambda: netns.add_route("fd00::/64", dev="eth0"), InvalidValue),
            (lambda: netns.add_route("default", via="fd00::1"), InvalidValue),
            (lambda: netns.add_route("default", via=""), InvalidValue),
            (lambda: netns.add_route("default", dev=5), TypeError),
        ]
        for call, error in rows:
            with self.assertRaises(error):
                call()
        self.assertEqual(self.execs(), [])

    def test_read_only_refuses_each_action_first(self) -> None:
        node = fake_platform(self.fake, Limits(read_only=True)).node("w1")
        assert node is not None
        netns: Any = node.netns  # Any: the test gives values of a wrong type
        for name, call in (
            ("add_vlan", lambda: netns.add_vlan("eth0", "x", "v")),
            ("add_address", lambda: netns.add_address("eth0", 5)),
            ("set_link", lambda: netns.set_link("eth0", up="no")),
            ("add_route", lambda: netns.add_route("x")),
        ):
            with self.subTest(name), self.assertRaisesRegex(Refused, rf"w1: {name}\(\): the limits refuse it"):
                call()
        self.assertEqual(self.execs(), [])
