"""node.conntrack(), node.kernel_modules(), node.sysctl() and node.set_sysctl() against the output of beelink
(Debian, kernel 6.1)."""

from pathlib import Path
from typing import Any, override

from _fake import SDKTestCase, fake_platform

from ktest_api import CommandFailed, InvalidValue, KernelModule, Limits, NotFound, Refused, Result
from ktest_api._inventory import Node as SiteNode
from ktest_api._values import sysctl_path

NODES = [SiteNode("w1", "10.0.0.1", in_cluster=True)]
BEELINK = Path(__file__).parent / "fixtures" / "beelink"
GREP = ["grep", "-H", "^", "--"]


def text(name: str) -> str:
    return (BEELINK / name).read_text()


def answer(stdout: str, stderr: str = "", rc: int = 0) -> Any:
    return lambda **_: Result(rc, stdout, stderr, 0.0)


class KernelTest(SDKTestCase):
    @override
    def setUp(self) -> None:
        super().setUp()
        self.answer("node_list", NODES)

    def sent(self) -> list[tuple[Any, bool]]:
        return [(c["cmd"], c["sudo"]) for m, c in self.calls if m == "exec"]

    def test_conntrack_of_beelink(self) -> None:
        self.answer("exec", answer(text("conntrack.txt")))
        found = self.node_named("w1").conntrack()
        assert found is not None
        self.assertEqual((found.count, found.max), (205, 262144))
        self.assertEqual((found.invalid, found.drop, found.early_drop, found.insert_failed), (4, 0, 0, 0))
        self.assertEqual((found.found, found.search_restart), (0, 0))
        files = [
            "/proc/sys/net/netfilter/nf_conntrack_count",
            "/proc/sys/net/netfilter/nf_conntrack_max",
            "/proc/net/stat/nf_conntrack",
        ]
        self.assertEqual(self.sent(), [(GREP + files, False)])

    def test_conntrack_without_the_stat_file(self) -> None:
        lines = "\n".join(text("conntrack.txt").splitlines()[:2]) + "\n"
        self.answer("exec", answer(lines, "grep: /proc/net/stat/nf_conntrack: No such file or directory\n", 2))
        found = self.node_named("w1").conntrack()
        assert found is not None
        self.assertEqual((found.count, found.invalid, found.drop), (205, None, None))

    def test_a_column_that_the_kernel_does_not_have_is_none(self) -> None:
        stat = "/proc/net/stat/nf_conntrack:entries found invalid\n"
        stat += "/proc/net/stat/nf_conntrack:0000000a 00000001 0000000f\n"
        count = "/proc/sys/net/netfilter/nf_conntrack_count:10\n/proc/sys/net/netfilter/nf_conntrack_max:100\n"
        self.answer("exec", answer(count + stat))
        found = self.node_named("w1").conntrack()
        assert found is not None
        self.assertEqual((found.found, found.invalid, found.drop, found.early_drop), (1, 15, None, None))

    def test_modules_of_beelink(self) -> None:
        self.answer("exec", answer(text("modules.txt")))
        modules = {m.name: m for m in self.node_named("w1").kernel_modules()}
        self.assertEqual(len(modules), 191)
        self.assertEqual(modules["inet_diag"], KernelModule("inet_diag", 24576, ["tcp_diag", "udp_diag"], "Live"))
        self.assertEqual(modules["tcp_diag"].used_by, [])
        self.assertIn("br_netfilter", modules)
        self.assertEqual(self.sent(), [(["cat", "/proc/modules"], False)])

    def test_a_flag_in_used_by_is_not_a_module(self) -> None:
        self.answer("exec", answer("a 10 1 [permanent],b, Live 0x0\n"))
        self.assertEqual(self.node_named("w1").kernel_modules()[0].used_by, ["b"])

    def test_sysctls_of_beelink(self) -> None:
        out = (
            "/proc/sys/net/ipv4/ip_forward:1\n/proc/sys/net/ipv4/tcp_rmem:4096\t131072\t6291456\n"
            "/proc/sys/net/ipv4/conf/eth0.100/rp_filter:2\n"
        )
        self.answer("exec", answer(out, "grep: /proc/sys/net/nosuch: No such file or directory\n", 2))
        names = ["net.ipv4.ip_forward", "net.ipv4.tcp_rmem", "net.nosuch", "net/ipv4/conf/eth0.100/rp_filter"]
        found = self.node_named("w1").sysctl(names)
        self.assertEqual(
            found,
            {
                "net.ipv4.ip_forward": "1",
                "net.ipv4.tcp_rmem": "4096\t131072\t6291456",
                "net.nosuch": None,
                "net/ipv4/conf/eth0.100/rp_filter": "2",
            },
        )
        (cmd, sudo) = self.sent()[0]
        self.assertEqual((cmd[:4], sudo), (GREP, False))
        self.assertEqual(
            sorted(cmd[4:]),
            [
                "/proc/sys/net/ipv4/conf/eth0.100/rp_filter",
                "/proc/sys/net/ipv4/ip_forward",
                "/proc/sys/net/ipv4/tcp_rmem",
                "/proc/sys/net/nosuch",
            ],
        )

    def test_an_empty_sysctl_is_empty_text(self) -> None:
        self.answer("exec", answer("", "", 1))
        self.assertEqual(self.node_named("w1").sysctl(["kernel.domainname"]), {"kernel.domainname": ""})

    def test_a_directory_raises(self) -> None:
        self.answer("exec", answer("", "grep: /proc/sys/net/ipv4: Is a directory\n", 2))
        with self.assertRaises(CommandFailed):
            self.node_named("w1").sysctl(["net.ipv4"])

    def test_the_file_limit_applies_to_sysctls(self) -> None:
        self.answer("exec", answer("/proc/sys/net/ipv4/ip_forward:1\n"))
        limits = Limits(allowed_file_paths=("/proc/sys/net/*", "/proc/sys/fs/[!b]*"))
        node = fake_platform(self.fake, limits).node("w1")
        assert node is not None
        self.assertEqual(node.sysctl(["net.ipv4.ip_forward"]), {"net.ipv4.ip_forward": "1"})
        for name in ("fs.binfmt_misc.status", "kernel.core_pattern", "fs/binfmt_misc/register"):
            with self.assertRaises(Refused, msg=name):
                node.sysctl(["net.ipv4.ip_forward", name])
        self.assertEqual(len(self.sent()), 1)

    def test_no_names_run_nothing(self) -> None:
        self.assertEqual(self.node_named("w1").sysctl([]), {})
        self.assertEqual(self.sent(), [])

    def test_sysctl_names(self) -> None:
        self.assertEqual(sysctl_path("net.ipv4.ip_forward"), "/proc/sys/net/ipv4/ip_forward")
        self.assertEqual(sysctl_path("net/ipv4/conf/eth0.100/mtu"), "/proc/sys/net/ipv4/conf/eth0.100/mtu")
        self.assertEqual(
            sysctl_path("net.bridge.bridge-nf-call-iptables"), "/proc/sys/net/bridge/bridge-nf-call-iptables"
        )
        for bad in (
            "",
            ".",
            "..",
            "net..x",
            "net/../x",
            "/etc/x",
            "net/./x",
            "a b",
            "a:b",
            "x" * 65,
            "a*",
        ):
            with self.subTest(name=bad), self.assertRaises(InvalidValue):
                sysctl_path(bad)


class SetSysctlTest(SDKTestCase):
    """node.set_sysctl(): read the old value, write the new one with tee under sudo, and undo() writes the old one."""

    @override
    def setUp(self) -> None:
        super().setUp()
        self.answer("node_list", NODES)

    def writes(self) -> list[tuple[Any, bool, Any]]:
        return [(c["cmd"], c["sudo"], c["stdin"]) for m, c in self.calls if m == "exec" and c["cmd"][0] == "tee"]

    def test_the_write_and_the_undo(self) -> None:
        self.answer("exec", answer("/proc/sys/net/ipv4/ip_local_port_range:32768\t60999\n"))
        handle = self.node_named("w1").set_sysctl("net.ipv4.ip_local_port_range", "1024 65000")
        tee = ["tee", "--", "/proc/sys/net/ipv4/ip_local_port_range"]
        self.assertEqual(self.writes(), [(tee, True, "1024 65000\n")])
        reads = [c["cmd"] for m, c in self.calls if m == "exec" and c["cmd"][0] == "grep"]
        self.assertEqual(reads, [[*GREP, "/proc/sys/net/ipv4/ip_local_port_range"]])
        handle.undo()
        handle.undo()  # a second undo does nothing
        self.assertEqual(self.writes(), [(tee, True, "1024 65000\n"), (tee, True, "32768\t60999\n")])

    def test_a_missing_sysctl_raises_not_found_and_writes_nothing(self) -> None:
        self.answer("exec", answer("", "grep: /proc/sys/net/nosuch: No such file or directory\n", 2))
        with self.assertRaises(NotFound):
            self.node_named("w1").set_sysctl("net.nosuch", "1")
        self.assertEqual(self.writes(), [])

    def test_a_refused_value_raises_command_failed(self) -> None:
        self.answer(
            "exec",
            lambda cmd, **_: (
                Result(1, "", "tee: /proc/sys/net/ipv4/ip_forward: Invalid argument\n", 0.0)
                if cmd[0] == "tee"
                else Result(0, "/proc/sys/net/ipv4/ip_forward:0\n", "", 0.0)
            ),
        )
        with self.assertRaisesRegex(CommandFailed, "Invalid argument"):
            self.node_named("w1").set_sysctl("net.ipv4.ip_forward", "x")

    def test_a_bad_value_runs_nothing(self) -> None:
        for value in ("1\n2", "1\r", "a\x00b"):
            with self.subTest(value=value), self.assertRaises(InvalidValue):
                self.node_named("w1").set_sysctl("net.ipv4.ip_forward", value)
        with self.assertRaises(TypeError):
            self.node_named("w1").set_sysctl("net.ipv4.ip_forward", 1)  # ty: ignore[invalid-argument-type]
        with self.assertRaises(InvalidValue):
            self.node_named("w1").set_sysctl("net/../../etc/shadow", "1")
        self.assertEqual([m for m, _ in self.calls if m == "exec"], [])

    def test_the_limits_apply(self) -> None:
        self.answer("exec", answer("/proc/sys/net/ipv4/ip_forward:0\n"))
        limited = fake_platform(self.fake, Limits(allowed_file_paths=("/proc/sys/net/*",))).node("w1")
        read_only = fake_platform(self.fake, Limits(read_only=True)).node("w1")
        assert limited is not None and read_only is not None
        with self.assertRaises(Refused):
            limited.set_sysctl("kernel.core_pattern", "core")
        with self.assertRaisesRegex(Refused, r"set_sysctl\(\): the limits refuse it \(read_only\)"):
            read_only.set_sysctl("net.ipv4.ip_forward", 5)  # ty: ignore[invalid-argument-type]
        self.assertEqual([m for m, _ in self.calls if m == "exec"], [])
        limited.set_sysctl("net.ipv4.ip_forward", "1")
        self.assertEqual(len(self.writes()), 1)


def modprobe_fails(stderr: str) -> Any:
    """The answer of the fake: modprobe fails with stderr, each other command succeeds with no output."""
    return lambda cmd=(), **_: Result(1, "", stderr, 0.0) if cmd[:1] == ["modprobe"] else Result(0, "", "", 0.0)


class ModuleTest(SDKTestCase):
    """node.load_module() and node.unload_module(), with /proc/modules of beelink: it has br_netfilter, and
    not nlmon."""

    @override
    def setUp(self) -> None:
        super().setUp()
        self.answer("node_list", NODES)
        self.answer("exec", lambda cmd=(), **_: Result(0, text("modules.txt") if cmd[:1] == ["cat"] else "", "", 0.0))

    def modprobes(self) -> list[tuple[Any, bool]]:
        return [(c["cmd"], c["sudo"]) for m, c in self.calls if m == "exec" and c["cmd"][0] == "modprobe"]

    def test_load_and_undo(self) -> None:
        handle = self.node_named("w1").load_module("nlmon")
        handle.undo()
        handle.undo()  # a second undo does nothing
        self.assertEqual(
            self.modprobes(), [(["modprobe", "--", "nlmon"], True), (["modprobe", "-r", "--", "nlmon"], True)]
        )

    def test_load_of_a_loaded_module_gives_a_handle_that_does_nothing(self) -> None:
        handle = self.node_named("w1").load_module("br-netfilter")  # /proc/modules has br_netfilter
        handle.undo()
        self.assertEqual(self.modprobes(), [(["modprobe", "--", "br-netfilter"], True)])

    def test_unload_and_undo(self) -> None:
        handle = self.node_named("w1").unload_module("br_netfilter")
        handle.undo()
        self.assertEqual(
            self.modprobes(),
            [(["modprobe", "-r", "--", "br_netfilter"], True), (["modprobe", "--", "br_netfilter"], True)],
        )

    def test_unload_of_a_module_that_is_not_loaded_gives_a_handle_that_does_nothing(self) -> None:
        handle = self.node_named("w1").unload_module("nlmon")
        handle.undo()
        self.assertEqual(self.modprobes(), [(["modprobe", "-r", "--", "nlmon"], True)])

    def test_a_missing_module_raises_not_found(self) -> None:
        missing = "modprobe: FATAL: Module nosuch not found in directory /lib/modules/6.1.0-40-amd64\n"
        self.answer("exec", modprobe_fails(missing))
        with self.assertRaisesRegex(NotFound, "w1: no kernel module nosuch"):
            self.node_named("w1").load_module("nosuch")

    def test_a_module_in_use_raises_command_failed(self) -> None:
        in_use = "modprobe: FATAL: Module br_netfilter is in use.\n"
        self.answer("exec", modprobe_fails(in_use))
        with self.assertRaisesRegex(CommandFailed, "is in use"):
            self.node_named("w1").unload_module("br_netfilter")

    def test_a_bad_name_runs_nothing_and_read_only_refuses_first(self) -> None:
        node: Any = self.node_named("w1")  # Any: the test gives values of a wrong type
        for name in ("", "a b", "a/b", "a.ko", "x" * 56, "a\x00b"):
            with self.subTest(name=name), self.assertRaises(InvalidValue):
                node.load_module(name)
        with self.assertRaises(TypeError):
            node.unload_module(5)
        read_only: Any = fake_platform(self.fake, Limits(read_only=True)).node("w1")
        for call in (read_only.load_module, read_only.unload_module):
            with self.assertRaisesRegex(Refused, r"_module\(\): the limits refuse it \(read_only\)"):
                call(5)
        self.assertEqual([m for m, _ in self.calls if m == "exec"], [])
