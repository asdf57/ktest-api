"""The questions about a node and its network namespace, against the output of a real node (the fixtures
of beelink: Debian 13, iproute2 6.15, Flannel with VXLAN): the exact commands and the fields."""

import datetime
import json
from pathlib import Path
from typing import Any, override

from _fake import SDKTestCase

from ktest_api import CommandFailed, InvalidValue, JSONError, LogText, NextHop, Result
from ktest_api._inventory import Node as SiteNode
from ktest_api.deb import AptChange, parse_apt_history

NODES = [SiteNode("w1", "10.0.0.1", in_cluster=True)]
BEELINK = Path(__file__).parent / "fixtures" / "beelink"


def text(name: str) -> str:
    return (BEELINK / name).read_text()


def ok(stdout: str) -> Result:
    return Result(0, stdout, "", 0.0)


class Table:
    """The answer of the fake SSH client: the Result of the first key that is a part of the command."""

    def __init__(self, table: dict[str, Result]) -> None:
        self.table = table

    def __call__(self, cmd: Any, **_: object) -> Result:
        line = " ".join(cmd) if isinstance(cmd, list) else cmd
        return next((r for k, r in self.table.items() if k in line), ok(""))


FACTS = {
    "uname": ok(text("uname.txt")),
    "grep -H": ok(text("grep.txt")),
    "lscpu": ok(text("lscpu.json")),
    "timedatectl show": ok(text("timedatectl-show.txt")),
    "timesync-status": ok(text("timesync-status.txt")),
}

APT_FILES = "/var/log/apt/history.log.1.gz\n/var/log/apt/history.log\n/var/log/apt/history.log.2.gz\n"
APT = {"find /var/log/apt": ok(APT_FILES), "zcat": ok(text("apt-history.txt"))}
# A stanza with the other lists of apt: an upgrade, a removal, a purge, a downgrade, and an error.
APT_OTHER = """Start-Date: 2026-12-01  10:00:00
Commandline: apt-get dist-upgrade
Upgrade: libc6:amd64 (2.41-12, 2.41-12+deb13u4), jq:amd64 (1.7.1-6, 1.7.1-6+deb13u3)
Downgrade: curl:amd64 (8.14.1-2+deb13u5, 8.14.1-2)
Remove: tcpdump:amd64 (4.99.5-2)
Purge: libonig5:amd64 (6.9.9-1+b1)
Reinstall: acl:amd64 (2.3.2-2+b1)
Error: Sub-process /usr/bin/dpkg returned an error code (1)
"""


class SiteReadTest(SDKTestCase):
    @override
    def setUp(self) -> None:
        super().setUp()
        self.answer("node_list", NODES)

    def sent(self) -> list[tuple[Any, bool]]:
        return [(c["cmd"], c["sudo"]) for m, c in self.calls if m == "exec"]

    def test_facts(self) -> None:
        self.answer("exec", Table(FACTS))
        facts = self.node_named("w1").facts()
        self.assertEqual(
            (facts.hostname, facts.os_name, facts.os_version, facts.kernel, facts.architecture),
            ("beelink", "Debian GNU/Linux", "13", "6.1.0-45-amd64", "x86_64"),
        )
        self.assertEqual((facts.cpus, facts.cpu_model, facts.memory_bytes), (4, "Intel(R) N200", 16140008 * 1024))
        self.assertEqual((facts.uptime, facts.boot_time, facts.ntp_synchronized), (7325.62, 1797807866.0, True))
        self.assertAlmostEqual(facts.clock_offset or 0.0, -0.014453)
        self.assertIsNone(facts.raw)
        grep = ["grep", "-H", "-e", "^NAME=", "-e", "^VERSION_ID=", "-e", "^MemTotal:", "-e", "^btime ", "-e", "^[0-9]"]
        files = ["--", "/etc/os-release", "/usr/lib/os-release", "/proc/meminfo", "/proc/stat", "/proc/uptime"]
        self.assertEqual(
            self.sent(),
            [
                (["uname", "-n", "-r", "-m"], False),
                (grep + files, False),
                (["lscpu", "-J"], False),
                (["timedatectl", "show"], False),
                (["timeout", "-k", "1", "5", "timedatectl", "timesync-status"], False),
            ],
        )

    def test_a_clock_offset_that_is_not_a_number_is_a_wrong_form(self) -> None:
        # 2e: the old facts() raised a bare ValueError for "1.2.3ms".
        self.answer("exec", Table({**FACTS, "timesync-status": ok("       Offset: 1.2.3ms\n")}))
        with self.assertRaisesRegex(JSONError, "the offset is not a number"):
            self.node_named("w1").facts()

    def test_the_os_comes_from_usr_lib_if_etc_has_no_os_release(self) -> None:
        # os-release(5): /etc/os-release wins. Without it, /usr/lib/os-release.
        procs = "".join(line + "\n" for line in text("grep.txt").splitlines() if line.startswith("/proc/"))
        usr = '/usr/lib/os-release:NAME="Fedora Linux"\n/usr/lib/os-release:VERSION_ID=41\n'
        etc = '/etc/os-release:NAME="Debian GNU/Linux"\n'
        no_etc = "grep: /etc/os-release: No such file or directory\n"
        no_usr = "grep: /usr/lib/os-release: No such file or directory\n"
        for out, err, expect in (
            (usr + procs, no_etc, ("Fedora Linux", "41")),
            (etc + usr + procs, "", ("Debian GNU/Linux", "")),
            (etc + procs, no_usr, ("Debian GNU/Linux", "")),
        ):
            self.answer("exec", Table({**FACTS, "grep -H": Result(2 if err else 0, out, err, 0.0)}))
            facts = self.node_named("w1").facts()
            self.assertEqual((facts.os_name, facts.os_version), expect)
        for err in (
            no_etc + no_usr,
            no_etc + "grep: /proc/stat: No such file or directory\n",
            "grep: x: Input/output error\n",
        ):
            self.answer("exec", Table({**FACTS, "grep -H": Result(2, procs, err, 0.0)}))
            with self.assertRaises(CommandFailed, msg=err):
                self.node_named("w1").facts()

    def test_no_offset_without_timesyncd_or_in_time(self) -> None:
        stderr = "Failed to query server: The name org.freedesktop.timesync1 was not provided by any .service files"
        self.answer("exec", Table({**FACTS, "timesync-status": Result(1, "", stderr, 0.0)}))
        self.assertIsNone(self.node_named("w1").facts().clock_offset)
        for rc in (124, 137):  # the node stopped timesync-status: D-Bus waits for a start of timesyncd
            self.answer("exec", Table({**FACTS, "timesync-status": Result(rc, "", "", 5.0)}))
            facts = self.node_named("w1").facts()
            self.assertIsNone(facts.clock_offset)
            self.assertEqual(facts.hostname, "beelink")
        self.answer("exec", Table({**FACTS, "timesync-status": Result(1, "", "Permission denied", 0.0)}))
        with self.assertRaises(CommandFailed):
            self.node_named("w1").facts()

    def test_lscpu_with_children(self) -> None:
        nested = {"lscpu": [{"field": "CPU(s):", "data": "8"}, {"field": "Vendor ID:", "data": "ARM", "children": [
            {"field": "Model name:", "data": "Cortex-A72"}]}]}  # fmt: skip
        self.answer("exec", Table({**FACTS, "lscpu": ok(json.dumps(nested))}))
        facts = self.node_named("w1").facts()
        self.assertEqual((facts.cpus, facts.cpu_model), (8, "Cortex-A72"))

    def test_sockets(self) -> None:
        self.answer("exec", ok(text("ss.txt")))
        sockets = self.node_named("w1").netns.sockets()
        self.assertEqual(self.sent(), [(["ss", "-H", "-l", "-n", "-t", "-u", "-p"], True)])
        vxlan, containerd = sockets[0], sockets[1]
        self.assertEqual((vxlan.protocol, vxlan.state, vxlan.port, vxlan.processes), ("udp", "UNCONN", 8472, []))
        self.assertEqual((containerd.address, containerd.port), ("127.0.0.1", 43729))
        self.assertEqual([(p.name, p.pid) for p in containerd.processes], [("containerd", 823)])
        self.assertEqual([(s.address, s.port) for s in sockets[-3:]], [("*", 10256), ("*", 10250), ("::", 22)])

    def test_routes_and_rules(self) -> None:
        self.answer("exec", Table({"ip -j route": ok(text("route.json")), "ip -j rule": ok(text("rule.json"))}))
        netns = self.node_named("w1").netns
        routes = netns.routes()
        default, _, flannel = routes[0], routes[1], routes[2]
        self.assertEqual((default.destination, default.gateway, default.device), ("default", "10.1.1.1", "enp1s0"))
        self.assertEqual((default.protocol, default.source, default.metric), ("dhcp", "10.1.1.243", 100))
        self.assertEqual(
            (flannel.destination, flannel.device, flannel.flags), ("172.28.0.0/24", "flannel.1", ["onlink"])
        )
        rules = netns.route_rules()
        self.assertEqual([(r.priority, r.source, r.table) for r in rules], [(0, "all", "local"), (32766, "all", "main"),
            (32767, "all", "default")])  # fmt: skip
        self.assertEqual(
            self.sent(),
            [(["ip", "-j", "route", "show", "table", "main"], False), (["ip", "-j", "rule", "show"], False)],
        )

    def test_a_multipath_route_has_its_next_hops(self) -> None:
        # The form of ip -j route for an ECMP route: no gateway and no dev at the top, and "nexthops".
        multipath = {
            "dst": "10.9.0.0/24",
            "protocol": "static",
            "flags": [],
            "nexthops": [
                {"gateway": "10.1.1.1", "dev": "eth0", "weight": 1, "flags": []},
                {"gateway": "10.1.2.1", "dev": "eth1", "weight": 2, "flags": ["onlink"]},
                "not an object",
            ],
        }
        blackhole = {"type": "blackhole", "dst": "10.8.0.0/24", "flags": []}
        single = {"dst": "default", "gateway": "10.1.1.1", "dev": "eth0", "flags": []}
        self.answer("exec", ok(json.dumps([multipath, blackhole, single])))
        ecmp, hole, one = self.node_named("w1").netns.routes()
        self.assertEqual((ecmp.gateway, ecmp.device), ("", ""))
        self.assertEqual(
            ecmp.nexthops,
            [NextHop("10.1.1.1", "eth0", 1, []), NextHop("10.1.2.1", "eth1", 2, ["onlink"])],
        )
        self.assertEqual((hole.type, hole.device, hole.nexthops), ("blackhole", "", []))
        self.assertEqual((one.gateway, one.device, one.nexthops), ("10.1.1.1", "eth0", []))

    def test_a_rule_with_a_prefix_and_a_mark(self) -> None:
        rule = {
            "priority": 100,
            "src": "10.0.0.0",
            "srclen": 8,
            "fwmark": "0x1",
            "fwmask": "0xff",
            "action": "unreachable",
        }
        self.answer("exec", ok(json.dumps([rule])))
        [found] = self.node_named("w1").netns.route_rules()
        self.assertEqual(
            (found.source, found.fwmark, found.table, found.action), ("10.0.0.0/8", "0x1/0xff", "", "unreachable")
        )

    def test_a_question_reads_as_the_ssh_user_by_default(self) -> None:
        self.answer("exec", ok("/etc/hosts\n"))
        node = self.node_named("w1")
        node.has_file("/etc/hosts")
        node.has_file("/var/lib/kubelet/config.yaml", sudo=True)
        node.real_path("/etc/hosts")
        sent = [(c["cmd"][0], c["sudo"]) for m, c in self.calls if m == "exec"]
        self.assertEqual(sent, [("stat", False), ("stat", True), ("realpath", False)])

    def test_boot_timeline_uses_sudo_only_for_the_stat_of_a_file(self) -> None:
        head = ok("b1\n10.0 20.0\nbtime 1000\n")
        self.answer("exec", lambda cmd, **_: head if "random/boot_id" in cmd[1] else ok("1100\n"))
        node = self.node_named("w1")
        node.systemd.boot_timeline(files=["/var/lib/kubelet/config.yaml"], sudo=True)
        node.systemd.boot_timeline(files=["/etc/hosts"])
        sent = [(c["cmd"][0], c["sudo"]) for m, c in self.calls if m == "exec"]
        self.assertEqual([s for c, s in sent if c != "stat"], [False] * 6)
        self.assertEqual([s for c, s in sent if c == "stat"], [True, False])

    def test_fdb_of_flannel(self) -> None:
        self.answer("exec", Table({"bridge": ok(text("fdb-flannel.json"))}))
        entries = self.node_named("w1").netns.fdb("flannel.1")
        assert entries is not None
        self.assertEqual(
            [(e.mac, e.device, e.destination, e.state) for e in entries],
            [
                ("ee:2d:5d:3e:fe:7e", "flannel.1", "10.1.1.26", "permanent"),
                ("fe:27:49:39:94:15", "flannel.1", "10.1.1.28", "permanent"),
            ],
        )
        self.assertEqual(
            self.sent(),
            [
                (["ip", "-j", "link", "show", "dev", "flannel.1"], False),
                (["bridge", "-j", "fdb", "show", "dev", "flannel.1"], False),
            ],
        )

    def test_fdb_of_a_bridge(self) -> None:
        self.answer("exec", Table({"bridge": ok(text("fdb-cni0.json"))}))
        entries = self.node_named("w1").netns.fdb("cni0")
        assert entries is not None
        self.assertEqual((entries[-2].vlan, entries[-2].master, entries[0].flags), (1, "cni0", ["self"]))

    def test_fdb_of_a_missing_device_runs_no_bridge(self) -> None:
        self.answer("exec", Result(1, "", 'Device "nosuch" does not exist.\n', 0.0))
        self.assertIsNone(self.node_named("w1").netns.fdb("nosuch"))
        self.assertEqual(self.sent(), [(["ip", "-j", "link", "show", "dev", "nosuch"], False)])
        with self.assertRaises(InvalidValue):
            self.node_named("w1").netns.fdb("--all")

    def test_neighbors(self) -> None:
        self.answer("exec", ok(text("neigh.json")))
        neighbors = self.node_named("w1").netns.neighbors()
        flannel = [n for n in neighbors if n.device == "flannel.1"]
        self.assertEqual(
            [(n.address, n.mac, n.states) for n in flannel],
            [("172.28.2.0", "ee:2d:5d:3e:fe:7e", ["PERMANENT"]), ("172.28.0.0", "fe:27:49:39:94:15", ["PERMANENT"])],
        )
        self.assertEqual(self.sent(), [(["ip", "-j", "neigh", "show"], False)])

    def test_the_vxlan_settings_of_an_interface(self) -> None:
        self.answer("exec", ok(text("addr-flannel.json")))
        found = self.node_named("w1").netns.interface("flannel.1")
        assert found is not None and found.vxlan is not None
        self.assertEqual((found.kind, found.mtu, found.mac), ("vxlan", 1450, "6e:b2:b1:cf:5e:60"))
        vxlan = found.vxlan
        self.assertEqual((vxlan.id, vxlan.port, vxlan.local, vxlan.device), (1, 8472, "10.1.1.243", "enp1s0"))
        self.assertEqual((vxlan.remote, vxlan.learning, vxlan.udp_csum), ("", False, True))

    def test_an_interface_with_no_driver_information(self) -> None:
        # lo: ethtool -i exits 71 with "Cannot get driver information: Operation not supported".
        link = [{"ifname": "lo", "mtu": 65536, "flags": ["UP", "LOOPBACK"], "address": "00:00:00:00:00:00"}]
        no_info = Result(71, "", "Cannot get driver information: Operation not supported", 0.0)
        self.answer("exec", Table({"ip -j": ok(json.dumps(link)), "ethtool": no_info}))
        found = self.node_named("w1").netns.interface("lo")
        assert found is not None
        self.assertIsNone(found.driver())

    def test_the_driver_of_a_nic(self) -> None:
        link = [{"ifname": "enp1s0", "mtu": 1500, "flags": ["UP"], "address": "e8:ff:1e:d4:03:fa"}]
        self.answer("exec", Table({"ip -j": ok(json.dumps(link)), "ethtool": ok(text("ethtool-i.txt"))}))
        found = self.node_named("w1").netns.interface("enp1s0")
        assert found is not None
        driver = found.driver()
        assert driver is not None
        self.assertEqual((driver.driver, driver.version, driver.firmware, driver.bus), ("r8169", "6.1.0-45-amd64", "",
            "0000:01:00.0"))  # fmt: skip
        self.assertEqual(self.sent()[-1], (["ethtool", "-i", "enp1s0"], False))


class UnitTest(SDKTestCase):
    @override
    def setUp(self) -> None:
        super().setUp()
        self.answer("node_list", NODES)

    def test_the_unit_kubelet_of_beelink(self) -> None:
        self.answer("exec", ok(text("systemctl-show-kubelet.txt")))
        unit = self.node_named("w1").systemd.unit("kubelet")
        assert unit is not None
        self.assertEqual((unit.name, unit.load_state, unit.active_state, unit.sub_state), ("kubelet.service", "loaded",
            "active", "running"))  # fmt: skip
        self.assertEqual((unit.main_pid, unit.exec_main_code, unit.exec_main_status, unit.restarts), (2800, 0, 0, 0))
        self.assertEqual((unit.active, unit.inactive), (28.318, None))
        self.assertEqual(unit.fragment_path, "/etc/systemd/system/kubelet.service")
        cmd, sudo = self.calls[-1][1]["cmd"], self.calls[-1][1]["sudo"]
        self.assertEqual((cmd[:3], cmd[-2:], sudo), (["systemctl", "show", "-p"], ["--", "kubelet"], False))
        self.assertNotIn("Environment", cmd[3])

    def test_a_glob_runs_nothing(self) -> None:
        for name in ("kube*", "a b", "-x", "a?"):
            with self.subTest(name=name), self.assertRaises(InvalidValue):
                self.node_named("w1").systemd.unit(name)
        self.assertNotIn("exec", [m for m, _ in self.calls])


class ContainerLogTest(SDKTestCase):
    @override
    def setUp(self) -> None:
        super().setUp()
        self.answer("node_list", NODES)

    LINES = "2026-12-20T10:00:00.000000001Z one\n2026-12-20T10:00:01.000000001Z two\n"

    def test_no_limit_sends_no_limit(self) -> None:
        self.answer("exec", ok(self.LINES))
        self.assertEqual(self.node_named("w1").cri.logs("c1", tail=5), LogText("one\ntwo\n", False))
        sent = [(c["cmd"], c["sudo"]) for m, c in self.calls if m == "exec"]
        self.assertEqual(sent, [(["crictl", "logs", "--timestamps", "--tail", "5", "c1"], True)])

    def test_max_bytes_counts_only_the_text_of_the_log(self) -> None:
        self.answer("exec", ok(self.LINES))  # 8 bytes of text, 70 bytes with the times of crictl
        node = self.node_named("w1")
        self.assertEqual(node.cri.logs("c1", max_bytes=40), LogText("one\ntwo\n", False))
        self.assertEqual(node.cri.logs("c1", max_bytes=8), LogText("one\ntwo\n", False))
        self.assertEqual(node.cri.logs("c1", max_bytes=7), LogText("one\ntwo", True))
        self.assertEqual(self.calls[-1][1]["cmd"], ["crictl", "logs", "--timestamps", "c1"])  # no --limit-bytes

    def test_a_cut_text_has_at_most_max_bytes(self) -> None:
        self.answer("exec", ok("warning of crictl without a time\n"))
        self.assertEqual(self.node_named("w1").cri.logs("c1", max_bytes=7), LogText("warning", True))

    def test_values_of_a_wrong_form(self) -> None:
        for call in (
            lambda: self.node_named("w1").cri.logs("-x"),
            lambda: self.node_named("w1").cri.logs("c1", max_bytes=0),
            lambda: self.node_named("w1").cri.logs("c1", tail=0),
        ):
            with self.assertRaises(InvalidValue):
                call()
        self.assertNotIn("exec", [m for m, _ in self.calls])


class AptHistoryTest(SDKTestCase):
    """node.dpkg.history() against the apt history of beelink, and the lists that beelink does not have."""

    @override
    def setUp(self) -> None:
        super().setUp()
        self.answer("node_list", NODES)

    def sent(self) -> list[tuple[Any, bool]]:
        return [(c["cmd"], c["sudo"]) for m, c in self.calls if m == "exec"]

    def test_apt_history(self) -> None:
        self.answer("exec", Table(APT))
        events = self.node_named("w1").dpkg.history()
        find = ["find", "/var/log/apt", "-maxdepth", "1", "-type", "f", "-name", "history.log*"]
        files = ["/var/log/apt/history.log", "/var/log/apt/history.log.1.gz", "/var/log/apt/history.log.2.gz"]
        self.assertEqual(self.sent(), [(find, False), (["zcat", "-f", "--", *files], False)])
        self.assertEqual(len(events), 9)
        starts = [e.start for e in events]
        self.assertEqual(starts, sorted(starts, reverse=True))  # newest first, also across the files
        newest = events[0]
        self.assertEqual(newest.start, datetime.datetime(2026, 12, 20, 21, 49, 58))
        self.assertEqual(newest.end, datetime.datetime(2026, 12, 20, 21, 49, 59))
        self.assertEqual(
            (newest.commandline, newest.requested_by, newest.error), ("apt-get install -y -q tcpdump", "ansible", "")
        )
        self.assertEqual(newest.changes, [AptChange("install", "tcpdump", "amd64", "", "4.99.5-2", False)])
        self.assertIsNone(newest.raw)
        jq = next(e for e in events if e.start.day == 6 and e.start.month == 11)
        self.assertEqual(
            [(c.package, c.automatic) for c in jq.changes], [("libonig5", True), ("jq", False), ("libjq1", True)]
        )
        oldest = events[-1]  # the installer ran it: no Requested-By
        self.assertEqual((oldest.start, oldest.requested_by), (datetime.datetime(2026, 10, 11, 20, 50, 5), ""))
        self.assertEqual(len(oldest.changes), 149)

    def test_apt_history_since_and_package(self) -> None:
        self.answer("exec", Table(APT))
        node = self.node_named("w1")
        since = node.dpkg.history(since=datetime.datetime(2026, 11, 10))
        self.assertEqual([e.start.day for e in since], [20, 10, 10])
        curl = node.dpkg.history(package="curl")
        self.assertEqual([e.commandline.split()[-1] for e in curl], ["curl=8.14.1-2+deb13u5"])
        self.assertEqual(node.dpkg.history(package="jq:amd64")[0].start.day, 6)
        self.assertEqual(node.dpkg.history(package="nosuch"), [])
        with self.assertRaises(InvalidValue):
            node.dpkg.history(package="-o")
        with self.assertRaises(InvalidValue):
            node.dpkg.history(since=datetime.datetime(2026, 11, 10, tzinfo=datetime.UTC))

    def test_no_apt_history(self) -> None:
        missing = Result(1, "", "find: '/var/log/apt': No such file or directory", 0.0)
        self.answer("exec", Table({"find /var/log/apt": missing}))
        self.assertEqual(self.node_named("w1").dpkg.history(), [])
        self.answer("exec", Table({"find /var/log/apt": ok("")}))
        self.assertEqual(self.node_named("w1").dpkg.history(), [])
        self.assertEqual(len(self.sent()), 2)  # no zcat without files
        self.answer("exec", Table({"find /var/log/apt": Result(1, "", "Permission denied", 0.0)}))
        with self.assertRaises(CommandFailed):
            self.node_named("w1").dpkg.history()

    def test_apt_lists(self) -> None:
        event = parse_apt_history(APT_OTHER)[0]
        self.assertIsNone(event.end)  # apt stopped before End-Date
        self.assertEqual(event.error, "Sub-process /usr/bin/dpkg returned an error code (1)")
        self.assertEqual(
            event.changes,
            [
                AptChange("upgrade", "libc6", "amd64", "2.41-12", "2.41-12+deb13u4", False),
                AptChange("upgrade", "jq", "amd64", "1.7.1-6", "1.7.1-6+deb13u3", False),
                AptChange("downgrade", "curl", "amd64", "8.14.1-2+deb13u5", "8.14.1-2", False),
                AptChange("reinstall", "acl", "amd64", "2.3.2-2+b1", "2.3.2-2+b1", False),
                AptChange("remove", "tcpdump", "amd64", "4.99.5-2", "", False),
                AptChange("purge", "libonig5", "amd64", "6.9.9-1+b1", "", False),
            ],
        )
        self.assertEqual(parse_apt_history(""), [])
        with self.assertRaises(JSONError):
            parse_apt_history("Start-Date: yesterday\n", "w1")


# Lines of /proc/self/mountinfo: the root, a bind mount of a file (with a space in the root), and a tmpfs.
MOUNTINFO = (
    "22 1 8:1 / / rw,relatime shared:1 - ext4 /dev/sda1 rw,errors=remount-ro\n"
    "1234 22 8:1 /root/hold\\040dir/portmap /opt/cni/bin/portmap rw,relatime shared:1 - ext4 /dev/sda1 rw\n"
    "30 22 0:25 / /run rw,nosuid,nodev - tmpfs tmpfs rw,size=1024k,mode=755\n"
)


class MountsTest(SDKTestCase):
    @override
    def setUp(self) -> None:
        super().setUp()
        self.answer("node_list", NODES)

    def test_the_mounts_and_the_exact_command(self) -> None:
        self.answer("exec", ok(MOUNTINFO))
        mounts = self.node_named("w1").mounts()
        self.assertEqual([m.mount_point for m in mounts], ["/", "/opt/cni/bin/portmap", "/run"])
        bind = mounts[1]
        self.assertEqual((bind.mount_id, bind.parent_id, bind.major_minor), (1234, 22, "8:1"))
        self.assertEqual((bind.root, bind.fstype, bind.source), ("/root/hold dir/portmap", "ext4", "/dev/sda1"))
        self.assertEqual((mounts[2].options, mounts[2].super_options), ("rw,nosuid,nodev", "rw,size=1024k,mode=755"))
        self.assertIsNone(bind.raw)
        self.assertEqual(
            [(c["cmd"], c["sudo"]) for m, c in self.calls if m == "exec"], [(["cat", "/proc/self/mountinfo"], False)]
        )

    def test_raw_keeps_the_fields_as_the_kernel_wrote_them(self) -> None:
        self.answer("exec", ok(MOUNTINFO))
        raw = self.node_named("w1").mounts(raw=True)[1].raw
        assert raw is not None
        self.assertEqual((raw["root"], raw["optional"]), ("/root/hold\\040dir/portmap", "shared:1"))

    def test_the_escapes_are_decoded(self) -> None:
        self.answer("exec", ok("40 22 0:30 / /mnt/a\\011b\\012c\\134d rw - tmpfs tmpfs rw\n"))
        self.assertEqual(self.node_named("w1").mounts()[0].mount_point, "/mnt/a\tb\nc\\d")

    def test_a_wrong_form_raises(self) -> None:
        for wrong in ("", "22 1 8:1 / / rw\n", "x 1 8:1 / / rw - ext4 /dev/sda1 rw\n", "22 1 81 / / rw - ext4 a rw\n"):
            self.answer("exec", ok(wrong))
            with self.subTest(text=wrong), self.assertRaises(JSONError):
                self.node_named("w1").mounts()
