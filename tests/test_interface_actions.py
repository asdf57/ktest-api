"""The actions of an interface: set_feature(), set_rings() and set_channels(), against the fake node."""

from typing import Any, override

from _fake import SDKTestCase, fake_platform

from ktest_api import CommandFailed, InvalidValue, Limits, NotFound, Refused, Result
from ktest_api._inventory import Node as SiteNode
from ktest_api.net import Interface

NODES = [SiteNode("w1", "10.0.0.1", in_cluster=True)]
ETHTOOL_K = (
    "Features for eth0:\nrx-checksumming: on\ngeneric-receive-offload: on\n\ttx-checksum-ip-generic: off\n"
    "highdma: on [fixed]\n"
)
ETHTOOL_G = (
    "Ring parameters for eth0:\nPre-set maximums:\nRX:\t\t8192\nRX Mini:\tn/a\nTX:\t\t8192\n"
    "Current hardware settings:\nRX:\t\t1024\nRX Mini:\tn/a\nTX:\t\t512\n"
)
ETHTOOL_L = (
    "Channel parameters for eth0:\nPre-set maximums:\nRX:\t\tn/a\nTX:\t\tn/a\nOther:\t\tn/a\nCombined:\t16\n"
    "Current hardware settings:\nRX:\t\tn/a\nTX:\t\tn/a\nOther:\t\tn/a\nCombined:\t8\n"
)


def ok(stdout: str = "") -> Result:
    return Result(0, stdout, "", 0.0)


def node_answer(cmd: Any = (), **_: Any) -> Result:
    """The ethtool questions of eth0; each change succeeds."""
    reads = {"-k": ETHTOOL_K, "-g": ETHTOOL_G, "-l": ETHTOOL_L}
    return ok(reads.get(cmd[1], "")) if cmd[:1] == ["ethtool"] and cmd[1] in reads else ok()


class InterfaceActionTest(SDKTestCase):
    @override
    def setUp(self) -> None:
        super().setUp()
        self.answer("node_list", NODES)
        self.answer("exec", node_answer)

    def eth(self, limits: Limits | None = None) -> Interface:
        node = fake_platform(self.fake, limits).node("w1") if limits else self.node_named("w1")
        assert node is not None
        return Interface("eth0", "", None, 1500, True, [], "", None, node.netns)

    def changes(self) -> list[Any]:
        return [c["cmd"] for m, c in self.calls if m == "exec" and c["cmd"][1] in ("-K", "-G", "-L")]

    def execs(self) -> list[Any]:
        return [c for m, c in self.calls if m == "exec"]

    def test_set_feature_and_undo(self) -> None:
        handle = self.eth().set_feature("tx-checksum-ip-generic", True)
        handle.undo()
        handle.undo()  # a second undo does nothing
        self.assertEqual(
            self.changes(),
            [
                ["ethtool", "-K", "eth0", "tx-checksum-ip-generic", "on"],
                ["ethtool", "-K", "eth0", "tx-checksum-ip-generic", "off"],
            ],
        )
        self.assertTrue(all(c["sudo"] for c in self.execs() if c["cmd"][1] == "-K"))

    def test_set_feature_to_its_value_changes_nothing(self) -> None:
        self.eth().set_feature("generic-receive-offload", True).undo()
        self.eth().set_feature("highdma", True).undo()  # fixed, and on already
        self.assertEqual(self.changes(), [])

    def test_a_fixed_or_missing_feature_raises_and_changes_nothing(self) -> None:
        with self.assertRaisesRegex(InvalidValue, "fixed"):
            self.eth().set_feature("highdma", False)
        with self.assertRaises(NotFound):
            self.eth().set_feature("no-such-feature", False)
        self.assertEqual(self.changes(), [])

    def test_features_that_the_driver_does_not_show_raise_not_found(self) -> None:
        self.answer("exec", Result(1, "", "Cannot get device feature info: Operation not supported\n", 0.0))
        with self.assertRaises(NotFound):
            self.eth().set_feature("generic-receive-offload", False)

    def test_set_rings_sends_the_given_sizes_and_undo_sets_the_old_ones(self) -> None:
        handle = self.eth().set_rings(rx=4096)
        handle.undo()
        self.assertEqual(
            self.changes(), [["ethtool", "-G", "eth0", "rx", "4096"], ["ethtool", "-G", "eth0", "rx", "1024"]]
        )
        self.eth().set_rings(rx=2048, tx=2048).undo()
        self.assertEqual(self.changes()[-1], ["ethtool", "-G", "eth0", "rx", "1024", "tx", "512"])

    def test_set_rings_and_set_channels_to_their_values_change_nothing(self) -> None:
        self.eth().set_rings(rx=1024, tx=512).undo()
        self.eth().set_channels(combined=8).undo()
        self.assertEqual(self.changes(), [])
        self.eth().set_rings(rx=1024, tx=1024)  # one size changes: ethtool gets both
        self.assertEqual(self.changes(), [["ethtool", "-G", "eth0", "rx", "1024", "tx", "1024"]])

    def test_set_rings_over_the_maximum_raises_and_changes_nothing(self) -> None:
        with self.assertRaisesRegex(InvalidValue, "the maximum is 8192"):
            self.eth().set_rings(tx=8193)
        self.assertEqual(self.changes(), [])

    def test_set_channels_and_undo(self) -> None:
        handle = self.eth().set_channels(combined=4)
        handle.undo()
        self.assertEqual(
            self.changes(), [["ethtool", "-L", "eth0", "combined", "4"], ["ethtool", "-L", "eth0", "combined", "8"]]
        )

    def test_a_queue_that_the_driver_does_not_show_raises_not_found(self) -> None:
        with self.assertRaisesRegex(NotFound, "shows no rx"):
            self.eth().set_channels(rx=2)
        self.assertEqual(self.changes(), [])

    def test_a_refused_change_raises_command_failed(self) -> None:
        refused = Result(1, "", "netlink error: Invalid argument\n", 0.0)
        self.answer("exec", lambda cmd=("", ""), **kw: refused if cmd[1] == "-L" else node_answer(cmd))
        with self.assertRaisesRegex(CommandFailed, "Invalid argument"):
            self.eth().set_channels(combined=0)

    def test_an_interface_that_is_gone_raises_not_found(self) -> None:
        gone = Result(1, "", "netlink error: No such device\n", 0.0)
        self.answer("exec", lambda cmd=("", ""), **kw: gone if cmd[1] == "-G" else node_answer(cmd))
        with self.assertRaises(NotFound):
            self.eth().set_rings(rx=2048)

    def test_each_value_is_checked_before_a_command(self) -> None:
        eth: Any = self.eth()  # Any: the test gives values of a wrong type
        rows: list[tuple[Any, type[Exception]]] = [
            (lambda: eth.set_feature("Bad Name", True), InvalidValue),
            (lambda: eth.set_feature("-k", True), InvalidValue),
            (lambda: eth.set_feature("gro", "on"), TypeError),
            (eth.set_rings, InvalidValue),
            (lambda: eth.set_rings(rx=0), InvalidValue),
            (lambda: eth.set_rings(rx="1"), TypeError),
            (eth.set_channels, InvalidValue),
            (lambda: eth.set_channels(combined=-1), InvalidValue),
            (lambda: eth.set_channels(combined=True), TypeError),
        ]
        for call, error in rows:
            with self.assertRaises(error):
                call()
        self.assertEqual(self.execs(), [])

    def test_read_only_refuses_each_action_first(self) -> None:
        eth: Any = self.eth(Limits(read_only=True))
        for name, call in (
            ("set_feature", lambda: eth.set_feature(5, "x")),
            ("set_rings", lambda: eth.set_rings(rx="x")),
            ("set_channels", eth.set_channels),
        ):
            with self.subTest(name), self.assertRaisesRegex(Refused, rf"w1: {name}\(\): the limits refuse it"):
                call()
        self.assertEqual(self.execs(), [])
