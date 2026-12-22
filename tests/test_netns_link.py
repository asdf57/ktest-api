"""The namespace of a process (node.netns_of()) and the link actions of a namespace: move_link(), rename_link(),
delete_link() and set_mtu(), against the fake node."""

import json
from typing import Any, override

from _fake import SDKTestCase, fake_platform

from ktest_api import CommandFailed, InvalidValue, Limits, NotFound, Refused, Result
from ktest_api._inventory import Node as SiteNode

NODES = [SiteNode("w1", "10.0.0.1", in_cluster=True), SiteNode("w2", "10.0.0.2", in_cluster=True)]
NSENTER = ["nsenter", "--net=/proc/4321/ns/net", "--"]
NO_PROCESS = Result(1, "", "nsenter: cannot open /proc/4321/ns/net: No such file or directory\n", 0.0)


def link(up: bool, mtu: int = 1500) -> str:
    """The output of ip -j -d addr with the interface eth0."""
    return json.dumps([{"ifname": "eth0", "mtu": mtu, "flags": ["UP"] if up else [], "addr_info": []}])


def ip_shows(output: str) -> Any:
    """The answer of the fake: ip -j -d (also in nsenter) gives output, each other command gives no output."""
    return lambda cmd=(), **_: Result(0, output if "-j" in cmd else "", "", 0.0)


class NetnsLinkTest(SDKTestCase):
    @override
    def setUp(self) -> None:
        super().setUp()
        self.answer("node_list", NODES)

    def changes(self) -> list[Any]:
        return [c["cmd"] for m, c in self.calls if m == "exec" and "-j" not in c["cmd"]]

    def execs(self) -> list[Any]:
        return [c for m, c in self.calls if m == "exec"]

    def test_netns_of_runs_each_command_in_the_namespace_under_sudo(self) -> None:
        self.answer("exec", ip_shows(link(up=True)))
        netns = self.node_named("w1").netns_of(4321)
        self.assertEqual(
            (netns.label, repr(netns), netns.pid, netns.pod), ("w1/pid:4321", "NetNS(w1/pid:4321)", 4321, None)
        )
        self.assertEqual([i.name for i in netns.interfaces()], ["eth0"])
        self.assertEqual(self.execs()[0]["cmd"], [*NSENTER, "ip", "-j", "-d", "addr", "show"])
        self.assertTrue(self.execs()[0]["sudo"])
        eth = netns.interface("eth0")
        assert eth is not None
        self.assertIsNone(eth.device())  # sysfs of the node does not show the interfaces of another namespace

    def test_netns_of_runs_nothing_at_creation_and_checks_the_pid(self) -> None:
        node: Any = self.node_named("w1")  # Any: the test gives values of a wrong type
        node.netns_of(1)
        for pid, error in ((0, InvalidValue), (4194305, InvalidValue), (True, TypeError), ("1", TypeError)):
            with self.subTest(pid=pid), self.assertRaises(error):
                node.netns_of(pid)
        self.assertEqual(self.execs(), [])

    def test_a_process_that_does_not_exist_raises_not_found(self) -> None:
        self.answer("exec", NO_PROCESS)
        netns = self.node_named("w1").netns_of(4321)
        with self.assertRaisesRegex(NotFound, "w1/pid:4321: the process 4321 of the namespace does not exist"):
            netns.interfaces()
        with self.assertRaises(NotFound):
            netns.run(["true"], check=False)

    def test_a_probe_from_a_process_namespace_uses_nsenter(self) -> None:
        self.answer("exec", Result(1, "", "connect: Network is unreachable\n", 0.0))  # no reply: data, not an error
        result = self.node_named("w1").netns_of(4321).probe("10.0.0.2").run()
        self.assertEqual(result.sent, 0)
        cmds = [c["cmd"] for c in self.execs()]
        self.assertEqual([c[3] for c in cmds], ["ip", "ping"])
        self.assertTrue(all(c[:3] == NSENTER for c in cmds), cmds)
        self.assertTrue(all(c["sudo"] for c in self.execs()))

    def test_move_link_to_a_process_namespace_and_undo(self) -> None:
        self.answer("exec", ip_shows(link(up=True)))
        node = self.node_named("w1")
        handle = node.netns.move_link("eth0", node.netns_of(4321))
        handle.undo()
        self.assertEqual(
            self.changes(),
            [
                [*NSENTER, "true"],  # the process exists: ip would exit 255 for a pid that does not exist
                ["ip", "link", "set", "dev", "eth0", "netns", "4321"],
                [*NSENTER, "ip", "link", "set", "dev", "eth0", "netns", "1"],
            ],
        )
        self.assertTrue(all(c["sudo"] for c in self.execs() if "-j" not in c["cmd"]))

    def test_move_link_with_a_new_name_and_undo_gives_the_old_name(self) -> None:
        self.answer("exec", ip_shows(link(up=False)))
        node = self.node_named("w1")
        handle = node.netns_of(4321).move_link("eth0", node.netns, new_name="ext0")
        handle.undo()
        self.assertEqual(
            self.changes(),
            [
                [*NSENTER, "ip", "link", "set", "dev", "eth0", "netns", "1", "name", "ext0"],
                [*NSENTER, "true"],
                ["ip", "link", "set", "dev", "ext0", "netns", "4321", "name", "eth0"],
            ],
        )

    def test_move_link_of_an_up_link_with_a_new_name_raises_and_changes_nothing(self) -> None:
        self.answer("exec", ip_shows(link(up=True)))
        node = self.node_named("w1")
        with self.assertRaisesRegex(InvalidValue, r"eth0 is up: set_link\('eth0', up=False\)"):
            node.netns.move_link("eth0", node.netns_of(4321), new_name="ext0")
        self.assertEqual(self.changes(), [])

    def test_move_link_to_another_node_raises_and_runs_nothing(self) -> None:
        with self.assertRaisesRegex(InvalidValue, "on another node"):
            self.node_named("w1").netns.move_link("eth0", self.node_named("w2").netns)
        self.assertEqual(self.execs(), [])

    def test_move_link_of_a_missing_link_raises_not_found(self) -> None:
        self.answer("exec", ip_shows(link(up=False)))
        node = self.node_named("w1")
        with self.assertRaises(NotFound):
            node.netns.move_link("nosuch", node.netns_of(4321))
        self.assertEqual(self.changes(), [])

    def test_rename_link_and_undo(self) -> None:
        self.answer("exec", ip_shows(link(up=False)))
        handle = self.node_named("w1").netns.rename_link("eth0", "ext0")
        handle.undo()
        self.assertEqual(
            self.changes(),
            [
                ["ip", "link", "set", "dev", "eth0", "name", "ext0"],
                ["ip", "link", "set", "dev", "ext0", "name", "eth0"],
            ],
        )

    def test_rename_link_to_its_own_name_changes_nothing(self) -> None:
        self.answer("exec", ip_shows(link(up=True)))
        self.node_named("w1").netns.rename_link("eth0", "eth0").undo()
        self.assertEqual(self.changes(), [])

    def test_rename_link_of_an_up_link_raises_and_changes_nothing(self) -> None:
        self.answer("exec", ip_shows(link(up=True)))
        with self.assertRaisesRegex(InvalidValue, "eth0 is up"):
            self.node_named("w1").netns.rename_link("eth0", "ext0")
        self.assertEqual(self.changes(), [])

    def test_delete_link(self) -> None:
        netns = self.node_named("w1").netns
        self.assertIsNone(netns.delete_link("eth0"))
        self.answer("exec", Result(1, "", 'Cannot find device "eth0"\n', 0.0))
        with self.assertRaises(NotFound):
            netns.delete_link("eth0")
        netns.delete_link("eth0", ignore_not_found=True)
        self.answer("exec", Result(2, "", "RTNETLINK answers: Operation not supported\n", 0.0))
        with self.assertRaises(CommandFailed):
            netns.delete_link("lo", ignore_not_found=True)
        self.assertEqual(self.changes(), [["ip", "link", "delete", "dev", n] for n in ("eth0", "eth0", "eth0", "lo")])

    def test_set_mtu_and_undo(self) -> None:
        self.answer("exec", ip_shows(link(up=True, mtu=1500)))
        handle = self.node_named("w1").netns.set_mtu("eth0", 9000)
        handle.undo()
        self.assertEqual(
            self.changes(),
            [["ip", "link", "set", "dev", "eth0", "mtu", "9000"], ["ip", "link", "set", "dev", "eth0", "mtu", "1500"]],
        )

    def test_set_mtu_to_the_same_mtu_changes_nothing(self) -> None:
        self.answer("exec", ip_shows(link(up=True, mtu=1400)))
        self.node_named("w1").netns.set_mtu("eth0", 1400).undo()
        self.assertEqual(self.changes(), [])

    def test_each_value_is_checked_before_a_command(self) -> None:
        node = self.node_named("w1")
        netns: Any = node.netns  # Any: the test gives values of a wrong type
        rows: list[tuple[Any, type[Exception]]] = [
            (lambda: netns.move_link("eth0", "w1"), TypeError),
            (lambda: netns.move_link("eth0", netns, new_name=5), TypeError),
            (lambda: netns.move_link("a/b", netns), InvalidValue),
            (lambda: netns.rename_link("eth0", "a b"), InvalidValue),
            (lambda: netns.rename_link("eth0", None), TypeError),
            (lambda: netns.delete_link("eth0", ignore_not_found=1), TypeError),
            (lambda: netns.delete_link("-x"), InvalidValue),
            (lambda: netns.set_mtu("eth0", 67), InvalidValue),
            (lambda: netns.set_mtu("eth0", 65536), InvalidValue),
            (lambda: netns.set_mtu("eth0", "1500"), TypeError),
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
            ("move_link", lambda: netns.move_link("eth0", "x")),
            ("rename_link", lambda: netns.rename_link("eth0", 5)),
            ("delete_link", lambda: netns.delete_link(5)),
            ("set_mtu", lambda: netns.set_mtu("eth0", "x")),
        ):
            with self.subTest(name), self.assertRaisesRegex(Refused, rf"w1: {name}\(\): the limits refuse it"):
                call()
        self.assertEqual(self.execs(), [])
