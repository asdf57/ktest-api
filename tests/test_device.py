"""Tests for the interface questions (ethtool) and the device questions (sysfs, devlink, Mellanox), against
saved command output."""

import json
import shlex
from typing import Any, override

from _fake import SDKTestCase

import ktest_api
from ktest_api import CommandFailed, JSONError, NotFound, Result, VfCount
from ktest_api._inventory import Node as SiteNode
from ktest_api.device import Device, Mlx, parse_devlink_param, parse_mstconfig

IP_ADDR = json.dumps([{"ifname": "enp59s0f0", "mtu": 1500, "flags": ["UP"], "addr_info": []}])
ETHTOOL_I = (
    "driver: mlx5_core\nversion: 5.8-1.1.2\nfirmware-version: 16.35.2000 (MT_0000000080)\nbus-info: 0000:3b:00.0\n"
)
ETHTOOL = "Settings for enp59s0f0:\n\tSpeed: 25000Mb/s\n\tDuplex: Full\n\tAuto-negotiation: on\n\tLink detected: yes\n"
ETHTOOL_K = (
    "Features for enp59s0f0:\nrx-checksumming: on\ntcp-segmentation-offload: on\n"
    "\ttx-tcp-segmentation: on\nhw-tc-offload: off [fixed]\n"
)
ETHTOOL_G = (
    "Ring parameters for enp59s0f0:\nPre-set maximums:\nRX:\t\t8192\nRX Mini:\tn/a\nTX:\t\t8192\n"
    "Current hardware settings:\nRX:\t\t1024\nRX Mini:\tn/a\nTX:\t\t1024\nTCP data split:\toff\n"
)
ETHTOOL_C = (
    "Coalesce parameters for enp59s0f0:\nAdaptive RX: on  TX: off\nrx-usecs: 8\nrx-frames: 128\n"
    "CQE mode RX: on  TX: off\n"
)
ETHTOOL_A = "Pause parameters for enp59s0f0:\nAutonegotiate:\toff\nRX:\t\ton\nTX:\t\ton\n"
ETHTOOL_S = "NIC statistics:\n     rx_packets: 123\n     rx_discards_phy: 0\n     ch0_arm: -\n"
LINK_STATS = '[{"ifname": "enp59s0f0", "stats64": {"rx": {"packets": 123}, "tx": {"packets": 7}}}]'
# The sysfs device paths of the node: the target of the device link, the bus, the driver, the PF (a VF
# only), sriov_totalvfs (a PF only) and numa_node. Two ports of one function share one device.
SYSFS = {
    "/sys/class/net/enp59s0f0/device": ("0000:3b:00.0", "pci", "mlx5_core", "", True, "0"),
    "/sys/class/net/enp59s0f1/device": ("0000:3b:00.0", "pci", "mlx5_core", "", True, "0"),
    "/sys/class/net/enp59s0f0v0/device": ("0000:3b:00.2", "pci", "mlx5_core", "0000:3b:00.0", False, "0"),
    "/sys/class/net/eth0/device": ("virtio0", "virtio", "virtio_net", "", False, "-1"),
    "/sys/bus/pci/devices/0000:3b:00.2/physfn": ("0000:3b:00.0", "pci", "mlx5_core", "", True, "0"),
}


def find_output() -> str:
    """The output of find -printf '%p\\t%l\\n' for each path of SYSFS."""
    lines: list[str] = []
    for path, (address, bus, driver, physfn, sriov, _) in SYSFS.items():
        lines += [f"{path}\t../../../{address}", f"{path}/subsystem\t../../bus/{bus}"]
        lines.append(f"{path}/driver\t../../bus/{bus}/drivers/{driver}")
        lines += [f"{path}/physfn\t../{physfn}"] if physfn else []
        lines += [f"{path}/sriov_totalvfs\t"] if sriov else []
    return "".join(line + "\n" for line in lines)


NUMA = "".join(f"{path}/numa_node:{fields[5]}\n" for path, fields in SYSFS.items())
NO_DEVICE = Result(1, "", "find: '/sys/class/net/x/device': No such file or directory\n", 0.0)
IP_LINK_VFS = json.dumps(
    [
        {
            "ifname": "enp59s0f0",
            "vfinfo_list": [
                {
                    "vf": 0,
                    "address": "aa:bb:cc:00:00:01",
                    "vlan_list": [{"vlan": 100}],
                    "spoofchk": True,
                    "trust": False,
                    "link_state": "auto",
                },
                {
                    "vf": 1,
                    "address": "aa:bb:cc:00:00:02",
                    "vlan": 0,
                    "spoofchk": False,
                    "trust": True,
                    "link_state": "enable",
                },
            ],
        }
    ]
)
MSTFLINT = (
    "Image type:            FS4\nFW Version:            16.35.2000\nFW Release Date:       18.12.2022\n"
    "Base MAC:              b8cef6000000        8\nPSID:                  MT_0000000080\n"
)
MLXCONFIG = """
Device #1:
----------

Device type:    ConnectX5
Name:           MCX556A-ECA_Ax
Device:         0000:3b:00.0

Configurations:                                      Default         Current         Next Boot
         MEMIC_BAR_SIZE                              0               0               0
*        SRIOV_EN                                    False(0)        True(1)         True(1)
*        NUM_OF_VFS                                  0               8               16
The '*' shows parameters with next value different from default/current value.
"""
DEVLINK_SHOW = '{"dev":{"pci/0000:3b:00.0":{"index":0},"auxiliary/mlx5_core.eth.0":{"index":1}}}'
DEVLINK_INFO = json.dumps(
    {
        "info": {
            "pci/0000:3b:00.0": {
                "driver": "mlx5_core",
                "serial_number": "MT1234",
                "versions": {"running": {"fw.version": "16.35.2000"}},
            }
        }
    }
)


class Answers:
    """Answers an exec call with the first entry whose key is in the command."""

    def __init__(self, table: dict[str, Result]) -> None:
        self.table = table
        self.commands: list[str] = []

    def __call__(self, **params: Any) -> Result:
        cmd = params["cmd"]
        text = shlex.join(cmd) if isinstance(cmd, list) else cmd
        self.commands.append(text)
        for key, result in self.table.items():
            if key in text:
                return result
        return Result(1, "", f"no answer for {text}", 0.0)


def ok(stdout: str) -> Result:
    return Result(0, stdout, "", 0.0)


class NicTest(SDKTestCase):
    @override
    def setUp(self) -> None:
        super().setUp()
        self.answer("node_list", [SiteNode("w1", "10.0.0.1", in_cluster=True)])
        self.exec = Answers(
            {
                "ip -j -d addr": ok(IP_ADDR),
                "ethtool -i ": ok(ETHTOOL_I),
                "ethtool -k ": ok(ETHTOOL_K),
                "ethtool -g ": ok(ETHTOOL_G),
                "ethtool -c ": ok(ETHTOOL_C),
                "ethtool -a ": ok(ETHTOOL_A),
                "ethtool -S ": ok(ETHTOOL_S),
                "ip -j -s -s link": ok(LINK_STATS),
                "ethtool -l ": Result(1, "", "netlink error: Operation not supported", 0.0),
                "ethtool -m ": Result(1, "", "netlink error: Input/output error", 0.0),
                "ethtool enp59s0f0": ok(ETHTOOL),
                "ls -1 -- /sys/class/net": ok("enp59s0f0\nenp59s0f1\nenp59s0f0v0\neth0\nlo\n"),
                "virtfn": ok("virtfn0\t../0000:3b:00.2\nvirtfn1\t../0000:3b:00.3\n"),
                "find ": ok(find_output()),
                "grep -s -H": ok(NUMA),
                "sriov_numvfs": ok("8\n64\n"),
                "ls -1": ok("enp59s0f0\n"),
                "ip -j -d link": ok(IP_LINK_VFS),
                "devlink -j dev show": ok(DEVLINK_SHOW),
                "devlink -j dev info": ok(DEVLINK_INFO),
                "mstflint": ok(MSTFLINT),
                "mstconfig": ok(MLXCONFIG),
                "ofed_info": ok("MLNX_OFED_LINUX-5.8-1.1.2.1:\n"),
            }
        )
        self.answer("exec", self.exec)
        self.node = self.node_named("w1")

    def test_ethtool_questions(self) -> None:
        eth = self.node.netns.interface("enp59s0f0")
        assert eth is not None
        driver = eth.driver()
        assert driver is not None
        self.assertEqual((driver.driver, driver.bus), ("mlx5_core", "0000:3b:00.0"))
        link = eth.link()
        assert link is not None
        self.assertEqual((link.speed_mbps, link.duplex, link.autoneg, link.up), (25000, "full", True, True))
        features = eth.features()
        assert features is not None
        self.assertTrue(features["tcp-segmentation-offload"].on)
        self.assertTrue(features["tx-tcp-segmentation"].on)
        self.assertEqual((features["hw-tc-offload"].on, features["hw-tc-offload"].fixed), (False, True))
        rings = eth.rings()
        assert rings is not None
        self.assertEqual((rings["rx"].current, rings["rx"].max, set(rings)), (1024, 8192, {"rx", "tx"}))
        self.assertIsInstance(rings["rx"], ktest_api.Size)  # Size, not Limit: Limit clashed with Limits
        self.assertFalse(hasattr(ktest_api, "Limit"))
        self.assertEqual(
            eth.coalesce(),
            {
                "adaptive-rx": "on",
                "adaptive-tx": "off",
                "rx-usecs": "8",
                "rx-frames": "128",
                "cqe-mode-rx": "on",
                "cqe-mode-tx": "off",
            },
        )
        self.assertEqual(eth.pause(), {"autonegotiate": False, "rx": True, "tx": True})
        stats = eth.stats()
        self.assertEqual(
            (stats.kernel, stats.driver),
            ({"rx_packets": 123, "tx_packets": 7}, {"rx_packets": 123, "rx_discards_phy": 0}),
        )
        self.assertIsNone(eth.channels())  # not supported
        self.assertIsNone(eth.module())  # no module

    def test_link_of_an_interface_with_no_link_data_is_none(self) -> None:
        # pimreg: ethtool exits 75 and prints "No data available" on stdout (ethtool 6.19).
        self.exec.table["ethtool enp59s0f0"] = Result(75, "No data available\n", "", 0.0)
        eth = self.node.netns.interface("enp59s0f0")
        assert eth is not None
        self.assertIsNone(eth.link())

    def test_driver_n_a_is_empty(self) -> None:
        # A bridge: ethtool -i shows "N/A" for the firmware and the bus.
        bridge = "driver: bridge\nversion: 2.3\nfirmware-version: N/A\nexpansion-rom-version: \nbus-info: N/A\n"
        self.exec.table["ethtool -i "] = ok(bridge)
        eth = self.node.netns.interface("enp59s0f0")
        assert eth is not None
        driver = eth.driver()
        assert driver is not None
        self.assertEqual((driver.driver, driver.firmware, driver.bus), ("bridge", "", ""))

    def test_rings_with_no_number_are_none(self) -> None:
        # mt7921e: ethtool -g exits 0, and each value is "n/a".
        no_numbers = (
            "Ring parameters for wlp6s0:\nPre-set maximums:\nRX:\t\tn/a\nTX:\t\tn/a\n"
            "Current hardware settings:\nRX:\t\tn/a\nTX:\t\tn/a\nTX Push:\toff\n"
        )
        self.exec.table["ethtool -g "] = ok(no_numbers)
        self.exec.table["ethtool -l "] = ok(no_numbers.replace("Ring", "Channel"))
        eth = self.node.netns.interface("enp59s0f0")
        assert eth is not None
        self.assertIsNone(eth.rings())
        self.assertIsNone(eth.channels())

    def test_a_failure_raises(self) -> None:
        self.exec.table = {"ip -j -d addr": ok(IP_ADDR), "ethtool": Result(1, "", "Operation not permitted", 0.0)}
        eth = self.node.netns.interface("enp59s0f0")
        assert eth is not None
        for question in (eth.driver, eth.rings, eth.module):
            with self.assertRaisesRegex(CommandFailed, "Operation not permitted"):
                question()

    def test_an_interface_that_is_gone_raises_not_found(self) -> None:
        self.exec.table = {"ip -j -d addr": ok(IP_ADDR), "ethtool": Result(1, "", "No such device", 0.0)}
        eth = self.node.netns.interface("enp59s0f0")
        assert eth is not None
        for question in (eth.driver, eth.rings, eth.module):
            with self.assertRaisesRegex(NotFound, "enp59s0f0 does not exist any more"):
                question()

    def test_devices_with_a_bond(self) -> None:
        # The bonding driver adds bond0 (no device link) and the regular file bonding_masters.
        self.exec.table["ls -1 -- /sys/class/net"] = ok("bond0\nbonding_masters\nenp59s0f0\n")
        stderr = (
            "".join(
                f"find: '/sys/class/net/bond0/device{part}': No such file or directory\n"
                for part in ("", "/subsystem", "/driver", "/physfn", "/sriov_totalvfs")
            )
            + "find: '/sys/class/net/bonding_masters/device': Not a directory\n"
        )
        self.exec.table["find "] = Result(1, find_output(), stderr, 0.0)
        self.assertEqual([d.address for d in self.node.devices()], ["0000:3b:00.0"])  # only enp59s0f0 has a device

    def test_devices_raises_for_another_find_error(self) -> None:
        stderr = "find: '/sys/class/net/eth0/device': Permission denied\n"
        self.exec.table["find "] = Result(1, find_output(), stderr, 0.0)
        with self.assertRaisesRegex(CommandFailed, "Permission denied"):
            self.node.devices()

    def test_devlink_params_reads_all_devices_and_keeps_its_own(self) -> None:
        # An older kernel refuses `param show <handle>`, so ktest-api reads the dump of all devices.
        dump = {
            "param": {
                "pci/0000:3b:00.0": [
                    {"name": "enable_sriov", "type": "generic", "values": [{"cmode": "permanent", "value": True}]}
                ],
                "pci/0000:99:00.0": [
                    {"name": "max_macs", "type": "generic", "values": [{"cmode": "driverinit", "value": 1}]}
                ],
            }
        }
        self.exec.table["devlink -j dev param show"] = ok(json.dumps(dump))
        pf = self.node.devices()[0]
        self.assertEqual([p.name for p in pf.devlink_params()], ["enable_sriov"])
        self.assertTrue(any(c.endswith("devlink -j dev param show") for c in self.exec.commands))  # no device named

    def test_devlink_params_of_a_device_that_is_not_in_the_dump(self) -> None:
        self.exec.table["devlink -j dev param show"] = ok(json.dumps({"param": {}}))
        self.exec.table["stat -L"] = ok("")
        pf = self.node.devices()[0]
        self.assertEqual(pf.devlink_params(), [])  # the device exists: it has no parameters
        self.exec.table["stat -L"] = Result(1, "", "stat: cannot statx: No such file or directory", 0.0)
        with self.assertRaisesRegex(NotFound, "does not exist any more"):
            pf.devlink_params()

    def test_devlink_params_of_a_wrong_form_raise_json_error(self) -> None:
        pf = self.node.devices()[0]
        for dump in (
            {"param": ["x"]},
            {"param": {"pci/0000:3b:00.0": {"name": "x"}}},
            {"param": {"pci/0000:3b:00.0": ["x"]}},
        ):
            self.exec.table["devlink -j dev param show"] = ok(json.dumps(dump))
            with self.subTest(dump=dump), self.assertRaises(JSONError):
                pf.devlink_params()

    def test_devices_and_roles(self) -> None:
        devices = self.node.devices()
        self.assertEqual(
            [(d.address, d.role) for d in devices],
            [("0000:3b:00.0", "pf"), ("0000:3b:00.2", "vf"), ("virtio0", "device")],
        )
        pf, vf, virtio = devices
        self.assertEqual((pf.driver, pf.numa_node, virtio.numa_node), ("mlx5_core", 0, None))
        self.assertIsNone(pf.pf())
        self.assertEqual(vf.pf(), pf)  # the same address; the node is not compared
        self.assertIsNone(virtio.mlx())
        self.assertIsNone(vf.mlx())  # the firmware belongs to the PF
        self.assertIsNone(vf.vfs())  # R1: not a PF, as vf_count()
        self.assertIsNone(vf.vf_count())
        self.assertIsNone(virtio.devlink_info())  # not on the PCI bus
        self.assertEqual(virtio.devlink_params(), [])

    def test_interface_to_device(self) -> None:
        eth = self.node.netns.interface("enp59s0f0")
        assert eth is not None
        self.assertEqual(eth.device(), self.node.devices()[0])
        self.assertIn("/sys/class/net/enp59s0f0/device", self.exec.commands[-2])

    def test_vfs(self) -> None:
        pf = self.node.devices()[0]
        self.assertEqual(pf.vf_count(), VfCount(enabled=8, total=64))
        vfs = pf.vfs()
        assert vfs is not None
        self.assertEqual(
            [(v.index, v.address, v.vlan, v.spoof_check, v.trust) for v in vfs],
            [(0, "0000:3b:00.2", 100, True, False), (1, "0000:3b:00.3", 0, False, True)],
        )

    def test_devlink_without_instance(self) -> None:
        self.exec.table["stat -L"] = ok("")  # the VF still exists in sysfs, with no devlink instance
        vf = self.node.devices()[1]  # devlink dev show does not list it: the driver has no devlink instance
        self.assertIsNone(vf.devlink_info())
        self.assertEqual(vf.devlink_params(), [])
        self.assertFalse(any("dev info" in c for c in self.exec.commands))

    def test_devlink_and_mellanox(self) -> None:
        pf = self.node.devices()[0]
        info = pf.devlink_info()
        assert info is not None
        self.assertEqual(
            (info.driver, info.serial_number, info.running), ("mlx5_core", "MT1234", {"fw.version": "16.35.2000"})
        )
        self.assertEqual((info.fixed, info.stored), ({}, {}))
        mlx = pf.mlx()
        assert mlx is not None
        fw = mlx.firmware()
        self.assertEqual((fw.version, fw.psid, fw.release_date), ("16.35.2000", "MT_0000000080", "18.12.2022"))
        config = mlx.config()
        self.assertEqual(config["NUM_OF_VFS"].next_boot, "16")
        self.assertEqual((config["SRIOV_EN"].default, config["SRIOV_EN"].current), ("False(0)", "True(1)"))
        self.assertIn("sudo", str([p for m, p in self.calls if m == "exec"][-1]))
        mlx.config(["SRIOV_EN", "NUM_PF_MSIX[1]", "ESWITCH_HAIRPIN_DESCRIPTORS[0..2]"])
        self.assertEqual(
            [p for m, p in self.calls if m == "exec"][-1]["cmd"][-4:],
            ["query", "SRIOV_EN", "NUM_PF_MSIX[1]", "ESWITCH_HAIRPIN_DESCRIPTORS[0..2]"],
        )
        self.assertEqual(self.node.mlnx_ofed_version(), "MLNX_OFED_LINUX-5.8-1.1.2.1")

    def test_mstconfig_leaves_out_a_name_that_the_card_does_not_have(self) -> None:
        unknown = Result(3, "-E- Failed to find Param / TLV with name 'NOSUCH' port 0 module -1\n", "", 0.0)
        self.exec.table = {"query SRIOV_EN NOSUCH": unknown, "query NOSUCH": unknown, "mstconfig": ok(MLXCONFIG)}
        mlx = Mlx(self.node, "0000:3b:00.0")
        self.assertIn("SRIOV_EN", mlx.config(["SRIOV_EN", "NOSUCH"]))
        self.assertEqual(self.exec.commands[-1].split("query")[-1], " SRIOV_EN")
        self.assertEqual(mlx.config(["NOSUCH"]), {})
        self.assertTrue(self.exec.commands[-1].endswith("query NOSUCH"))  # no query of all settings

    def test_mstconfig_leaves_out_an_array_that_the_card_does_not_have(self) -> None:
        # The output of mstconfig 4.x on a ConnectX-5 for an item, and for a range, of an unknown array.
        item = Result(3, "-E- Failed to find Param / index out of range: NOPE_X[1]\n", "", 0.0)
        first = Result(3, "-E- Failed to find Param / index out of range: NOPE_X[0]\n", "", 0.0)
        self.exec.table = {"query SRIOV_EN 'NOPE_X[1]'": item, "query SRIOV_EN 'NOPE_X[0..2]'": first}
        self.exec.table["mstconfig"] = ok(MLXCONFIG)
        mlx = Mlx(self.node, "0000:3b:00.0")
        self.assertIn("SRIOV_EN", mlx.config(["SRIOV_EN", "NOPE_X[1]"]))
        self.assertEqual(self.exec.commands[-1].split("query")[-1], " SRIOV_EN")
        self.assertIn("SRIOV_EN", mlx.config(["SRIOV_EN", "NOPE_X[0..2]"]))
        self.assertEqual(self.exec.commands[-1].split("query")[-1], " SRIOV_EN")

    def test_devlink_info_that_the_driver_does_not_support_is_none(self) -> None:
        # mlx4_core, or a kernel before 6.2: the driver has a devlink instance but no info_get. R2: "not
        # supported" is None, as for the ethtool questions. The case of the text does not change the answer.
        for text in ("kernel answers: Operation not supported\n", "kernel answers: Operation Not Supported\n"):
            self.exec.table["devlink -j dev info"] = Result(1, "", text, 0.0)
            with self.subTest(text=text):
                self.assertIsNone(self.node.devices()[0].devlink_info())

    def test_a_device_that_is_gone_raises_not_found(self) -> None:
        no_file = Result(1, "", "No such file or directory", 0.0)
        self.exec.table = {
            "ip -j -d addr": ok(IP_ADDR),
            "stat -L": Result(1, "", "stat: cannot statx: No such file or directory", 0.0),
            "find ": NO_DEVICE,
            "ls -1": Result(2, "", "ls: cannot access: No such file or directory", 0.0),
            "sriov_numvfs": no_file,
            "devlink": Result(1, "", "devlink answers: No such device", 0.0),
            "mstflint": Result(1, "", "mstflint: cannot open the device", 0.0),
            "mstconfig": Result(1, "", "mstconfig: cannot open the device", 0.0),
        }
        pf = Device(node=self.node, address="0000:3b:00.0", bus="pci", driver="mlx5_core", role="pf", numa_node=0)
        vf = Device(node=self.node, address="0000:3b:00.2", bus="pci", driver="mlx5_core", role="vf", numa_node=0)
        mlx = Mlx(self.node, "0000:3b:00.0")
        for question in (
            pf.interfaces,
            vf.pf,
            pf.vf_count,
            pf.devlink_info,
            pf.devlink_params,
            mlx.firmware,
            mlx.config,
        ):
            with self.assertRaisesRegex(NotFound, "does not exist any more"):
                question()
        eth = self.node.netns.interface("enp59s0f0")
        assert eth is not None
        with self.assertRaisesRegex(NotFound, "the interface enp59s0f0 does not exist any more"):
            eth.device()

    def test_a_value_that_does_not_apply_to_an_existing_device(self) -> None:
        self.exec.table = {
            "ip -j -d addr": ok(IP_ADDR),
            "stat -L": ok(""),
            "find ": NO_DEVICE,
            "ls -1": Result(2, "", "ls: cannot access: No such file or directory", 0.0),
            "devlink": Result(1, "", "devlink: Operation not permitted", 0.0),
        }
        vf = Device(node=self.node, address="0000:3b:00.2", bus="pci", driver="mlx5_core", role="vf", numa_node=0)
        self.assertEqual(vf.interfaces(), [])  # no net/ directory
        self.assertIsNone(vf.pf())  # no physfn link
        eth = self.node.netns.interface("enp59s0f0")
        assert eth is not None
        self.assertIsNone(eth.device())  # a virtual interface
        with self.assertRaisesRegex(CommandFailed, "Operation not permitted"):
            vf.devlink_info()  # the device exists: the failure is not NotFound

    def test_devlink_param(self) -> None:
        param = parse_devlink_param(
            {"name": "enable_roce", "type": "generic", "values": [{"cmode": "driverinit", "value": True}]}
        )
        self.assertEqual((param.name, param.type, param.values), ("enable_roce", "generic", {"driverinit": True}))

    def test_ofed_not_installed_is_a_failure(self) -> None:
        self.exec.table = {"ofed_info": Result(127, "", "sh: 1: ofed_info: not found", 0.0)}
        with self.assertRaisesRegex(CommandFailed, "exited 127"):
            self.node.mlnx_ofed_version()

    def test_mstconfig_skips_other_lines(self) -> None:
        self.assertEqual(set(parse_mstconfig(MLXCONFIG)), {"MEMIC_BAR_SIZE", "SRIOV_EN", "NUM_OF_VFS"})


class NotThereRuleTest(SDKTestCase):
    """One rule for each "not there" and "not supported" answer (_stderr): the case of the text does not change
    the answer, and the exit code 127 (no tool) is always a failure."""

    @override
    def setUp(self) -> None:
        super().setUp()
        self.answer("node_list", [SiteNode("w1", "10.0.0.1", in_cluster=True)])
        self.exec = Answers({})
        self.answer("exec", self.exec)
        self.node = self.node_named("w1")

    def eth(self) -> Any:
        found = self.node.netns.interface("enp59s0f0")
        assert found is not None
        return found

    def test_not_supported_ignores_the_case_in_each_question(self) -> None:
        # The old module() matched "not supported" with the case: "Not Supported" raised CommandFailed.
        unsupported = Result(1, "", "netlink error: Operation Not Supported\n", 0.0)
        for option, question in (("-g", "rings"), ("-m", "module"), ("-k", "features"), ("-c", "coalesce")):
            self.exec.table = {"ip -j -d addr": ok(IP_ADDR), f"ethtool {option} ": unsupported}
            with self.subTest(question=question):
                self.assertIsNone(getattr(self.eth(), question)())

    def test_features_that_the_driver_does_not_support_are_none(self) -> None:
        # R2: the old features() raised CommandFailed for "not supported", as no other ethtool question did.
        self.exec.table = {"ip -j -d addr": ok(IP_ADDR), "ethtool -k ": Result(1, "", "Operation not supported", 0.0)}
        self.assertIsNone(self.eth().features())

    def test_a_missing_tool_is_a_failure_also_with_a_not_there_text(self) -> None:
        missing = Result(127, "", "sh: ethtool: not supported: No such file or directory\n", 0.0)
        self.exec.table = {"ip -j -d addr": ok(IP_ADDR), "ethtool": missing}
        for question in ("rings", "module", "features", "driver", "link"):
            with self.subTest(question=question), self.assertRaisesRegex(CommandFailed, "exited 127"):
                getattr(self.eth(), question)()
