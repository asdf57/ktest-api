"""The VF actions of a PF: Device.create_vfs(), Device.remove_vfs() and Device.set_vf(), against the fake
node."""

import json
from typing import Any, override

from _fake import SDKTestCase, fake_platform

from ktest_api import CommandFailed, InvalidValue, JSONError, Limits, NotFound, Refused, Result
from ktest_api._inventory import Node as SiteNode
from ktest_api.device import Device

NODES = [SiteNode("w1", "10.0.0.1", in_cluster=True)]
PF = "/sys/bus/pci/devices/0000:04:00.0"
IP_LINK = json.dumps(
    [
        {
            "ifname": "enp4s0f0np0",
            "vfinfo_list": [
                {"vf": 0, "address": "00:00:00:00:00:00", "vlan_list": [{}], "spoofchk": False, "trust": False},
                {"vf": 1, "address": "02:00:00:00:00:02", "vlan_list": [{"vlan": 7}], "spoofchk": True, "trust": True},
            ],
        }
    ]
)


def ok(stdout: str = "") -> Result:
    return Result(0, stdout, "", 0.0)


class Node:
    """The answers of the fake node: the VF counts in sysfs, the PF interface and its VFs."""

    def __init__(self, enabled: int, total: int = 32) -> None:
        self.enabled = enabled
        self.total = total
        self.tee: Result = ok()
        self.ip_set: Result = ok()

    def __call__(self, cmd: Any = None, stdin: Any = None, **_: Any) -> Result:
        argv = cmd if isinstance(cmd, list) else []
        if argv[:1] == ["cat"]:
            return ok(f"{self.enabled}\n{self.total}\n")
        if argv[:1] == ["tee"]:
            if self.tee.ok:
                self.enabled = int(str(stdin))
            return self.tee
        if argv[:1] == ["ls"]:
            return ok("enp4s0f0np0\n")
        if argv[:1] == ["find"]:
            return ok("virtfn0\t../0000:04:00.2\nvirtfn1\t../0000:04:00.3\n")
        if argv[:3] == ["ip", "-j", "-d"]:
            return ok(IP_LINK)
        if argv[:3] == ["ip", "link", "set"]:
            return self.ip_set
        return ok()


class VfTest(SDKTestCase):
    @override
    def setUp(self) -> None:
        super().setUp()
        self.answer("node_list", NODES)

    def pf(self, role: Any = "pf", limits: Limits | None = None) -> Device:
        node = fake_platform(self.fake, limits).node("w1") if limits else self.node_named("w1")
        assert node is not None
        return Device(node, "0000:04:00.0", "pci", "mlx5_core", role, 0)

    def writes(self) -> list[tuple[Any, bool, Any]]:
        return [(c["cmd"], c["sudo"], c["stdin"]) for m, c in self.calls if m == "exec" and c["cmd"][0] == "tee"]

    def ip_sets(self) -> list[Any]:
        return [c["cmd"] for m, c in self.calls if m == "exec" and c["cmd"][:3] == ["ip", "link", "set"]]

    def execs(self) -> list[Any]:
        return [c for m, c in self.calls if m == "exec"]

    def test_create_vfs_writes_the_count_and_undo_writes_0(self) -> None:
        node = Node(0)
        self.answer("exec", node)
        handle = self.pf().create_vfs(4)
        tee = ["tee", "--", f"{PF}/sriov_numvfs"]
        self.assertEqual(self.writes(), [(tee, True, "4\n")])
        handle.undo()
        handle.undo()  # a second undo does nothing
        self.assertEqual(self.writes(), [(tee, True, "4\n"), (tee, True, "0\n")])
        self.assertEqual(node.enabled, 0)

    def test_create_vfs_on_a_pf_with_vfs_raises_and_writes_nothing(self) -> None:
        self.answer("exec", Node(1))
        with self.assertRaisesRegex(InvalidValue, "has 1 VFs.*remove_vfs"):
            self.pf().create_vfs(2)
        self.assertEqual(self.writes(), [])

    def test_create_vfs_over_the_total_raises(self) -> None:
        self.answer("exec", Node(0, total=8))
        with self.assertRaisesRegex(InvalidValue, "at most 8 VFs"):
            self.pf().create_vfs(9)
        self.assertEqual(self.writes(), [])

    def test_a_refused_write_raises_command_failed(self) -> None:
        node = Node(0)
        node.tee = Result(1, "", "tee: sriov_numvfs: Cannot allocate memory\n", 0.0)
        self.answer("exec", node)
        with self.assertRaisesRegex(CommandFailed, "Cannot allocate memory"):
            self.pf().create_vfs(2)

    def test_remove_vfs_writes_0_and_undo_writes_the_old_count(self) -> None:
        node = Node(3)
        self.answer("exec", node)
        handle = self.pf().remove_vfs()
        self.assertEqual(node.enabled, 0)
        handle.undo()
        self.assertEqual([w[2] for w in self.writes()], ["0\n", "3\n"])
        self.assertEqual(node.enabled, 3)

    def test_remove_vfs_of_a_pf_with_no_vf_changes_nothing(self) -> None:
        self.answer("exec", Node(0))
        self.pf().remove_vfs().undo()
        self.assertEqual(self.writes(), [])

    def test_create_vfs_with_the_count_of_the_pf_changes_nothing(self) -> None:
        node = Node(4)
        self.answer("exec", node)
        self.pf().create_vfs(4).undo()
        self.assertEqual(self.writes(), [])
        self.assertEqual(node.enabled, 4)

    def test_set_vf_with_the_values_of_the_vf_changes_nothing(self) -> None:
        self.answer("exec", Node(2))
        self.pf().set_vf(1, mac="02:00:00:00:00:02", vlan=7, trust=True, spoofchk=True).undo()
        self.pf().set_vf(0, vlan=0, trust=False).undo()
        self.assertEqual(self.ip_sets(), [])

    def test_set_vf_sends_only_the_settings_that_change(self) -> None:
        self.answer("exec", Node(2))
        self.pf().set_vf(1, vlan=7, trust=False).undo()  # the VLAN does not change: it keeps its QoS
        base = ["ip", "link", "set", "dev", "enp4s0f0np0", "vf", "1"]
        self.assertEqual(self.ip_sets(), [[*base, "trust", "off"], [*base, "trust", "on"]])

    def test_a_device_that_is_not_a_pf_raises_and_runs_nothing(self) -> None:
        for role in ("vf", "device"):
            with self.subTest(role=role):
                for call in (
                    lambda d: d.create_vfs(1),
                    lambda d: d.remove_vfs(),
                    lambda d: d.set_vf(0, trust=True),
                ):
                    with self.assertRaisesRegex(InvalidValue, "is not a PF"):
                        call(self.pf(role))
        self.assertEqual(self.execs(), [])

    def test_set_vf_sends_the_given_settings_and_undo_sets_the_old_ones(self) -> None:
        self.answer("exec", Node(2))
        handle = self.pf().set_vf(1, mac="02:AA:00:00:00:01", vlan=100, trust=False, spoofchk=False)
        base = ["ip", "link", "set", "dev", "enp4s0f0np0", "vf", "1"]
        new = [*base, "mac", "02:aa:00:00:00:01", "vlan", "100", "trust", "off", "spoofchk", "off"]
        self.assertEqual(self.ip_sets(), [new])
        handle.undo()
        old = [*base, "mac", "02:00:00:00:00:02", "vlan", "7", "trust", "on", "spoofchk", "on"]
        self.assertEqual(self.ip_sets(), [new, old])
        self.assertTrue(all(c["sudo"] for c in self.execs() if c["cmd"][:3] == ["ip", "link", "set"]))

    def test_set_vf_restores_only_the_given_settings(self) -> None:
        self.answer("exec", Node(2))
        handle = self.pf().set_vf(0, vlan=100)
        handle.undo()
        base = ["ip", "link", "set", "dev", "enp4s0f0np0", "vf", "0"]
        self.assertEqual(self.ip_sets(), [[*base, "vlan", "100"], [*base, "vlan", "0"]])

    def test_set_vf_of_a_missing_vf_raises_not_found(self) -> None:
        self.answer("exec", Node(2))
        with self.assertRaisesRegex(NotFound, "has no VF 5"):
            self.pf().set_vf(5, trust=True)
        self.assertEqual(self.ip_sets(), [])

    def test_set_vf_of_a_pf_with_no_interface_raises_not_found(self) -> None:
        node = Node(2)
        self.answer("exec", lambda cmd=None, **kw: ok() if cmd and cmd[0] == "ls" else node(cmd, **kw))
        with self.assertRaisesRegex(NotFound, "has no interface"):
            self.pf().set_vf(0, trust=True)

    def test_set_vf_that_the_driver_refuses_raises_command_failed(self) -> None:
        node = Node(2)
        node.ip_set = Result(2, "", "RTNETLINK answers: Operation not supported\n", 0.0)
        self.answer("exec", node)
        with self.assertRaisesRegex(CommandFailed, "Operation not supported"):
            self.pf().set_vf(0, trust=True)

    def test_set_vf_with_no_mac_from_ip_and_a_mac_raises_json_error(self) -> None:
        no_mac = json.dumps([{"ifname": "enp4s0f0np0", "vfinfo_list": [{"vf": 0}]}])
        node = Node(1)
        self.answer("exec", lambda cmd=(), **kw: ok(no_mac) if cmd[:3] == ["ip", "-j", "-d"] else node(cmd, **kw))
        with self.assertRaises(JSONError):
            self.pf().set_vf(0, mac="02:00:00:00:00:01")
        self.assertEqual(self.ip_sets(), [])

    def test_set_vf_checks_each_value_before_it_runs(self) -> None:
        pf: Any = self.pf()  # Any: the test gives values of a wrong type
        rows: list[tuple[Any, type[Exception]]] = [
            (lambda: pf.set_vf(0), InvalidValue),
            (lambda: pf.set_vf(-1, trust=True), InvalidValue),
            (lambda: pf.set_vf("0", trust=True), TypeError),
            (lambda: pf.set_vf(0, mac="02:00:00:00:00"), InvalidValue),
            (lambda: pf.set_vf(0, mac=""), InvalidValue),
            (lambda: pf.set_vf(0, vlan=4096), InvalidValue),
            (lambda: pf.set_vf(0, vlan=True), TypeError),
            (lambda: pf.set_vf(0, trust=1), TypeError),
            (lambda: pf.set_vf(0, spoofchk="on"), TypeError),
        ]
        for call, error in rows:
            with self.assertRaises(error):
                call()
        with self.assertRaises(TypeError):
            pf.create_vfs("2")
        with self.assertRaises(InvalidValue):
            pf.create_vfs(0)
        self.assertEqual(self.execs(), [])

    def test_read_only_refuses_each_action_first(self) -> None:
        pf = self.pf(limits=Limits(read_only=True))
        for name, call in (
            ("create_vfs()", lambda: pf.create_vfs("x")),  # ty: ignore[invalid-argument-type]
            ("remove_vfs()", pf.remove_vfs),
            ("set_vf()", lambda: pf.set_vf(-1)),
        ):
            with self.subTest(name), self.assertRaisesRegex(Refused, rf"w1: {name[:-2]}\(\): the limits refuse it"):
                call()
        self.assertEqual(self.execs(), [])
