"""The MCP server: its tools, the values that they refuse, and the commands that they send."""

import asyncio
import contextlib
import inspect
import unittest
from collections.abc import Generator
from typing import Any, override
from unittest import mock

from _fake import SDKTestCase
from mcp.server.mcpserver.exceptions import ToolError

from ktest_api import Error, JSONError, Result
from ktest_api import Journal
from ktest_api._inventory import Node as SiteNode
from ktest_api import Event
from ktest_api.mcp_server import ReadTools, WriteTools, ask, build, event_row, file_refusal, node_row, tool_names

TOOL_NAMES = set(tool_names(ReadTools))

# What the read tools may use: the client methods, and the commands by their first words. Each
# reads only. HostileInputTest fails if a read tool uses something else.
READ_CLIENT_METHODS = {"node_list", "inventory", "exec", "k8s_get", "k8s_list", "k8s_logs"}
READ_COMMANDS = [
    ["cat", "--"],
    ["test", "-e"],
    ["realpath", "-e", "--"],
    ["journalctl"],
    ["env", "TZ=UTC", "journalctl", "--list-boots"],
    ["ps", "-eo"],
    ["dpkg-query", "-W"],
    ["iptables-save", "-t"],
    ["crictl", "ps"],
    ["df", "-B1"],
    ["openssl", "x509"],
    ["systemctl", "list-units"],
    ["systemctl", "show"],
    ["ip", "-j", "-d", "addr", "show"],
]
CLOCK = "printf '%s %s\\n' \"$(date +%s.%N)\" \"$(cut -d' ' -f1 /proc/uptime)\""  # the clock of crictl reads
# Options that make journalctl change files.
JOURNAL_WRITES = ("--vacuum", "--rotate", "--flush", "--sync", "--relinquish", "--setup-keys", "--update-catalog")

# A value that does harm if a shell runs it, or if a program takes it as an option.
HOSTILE = "x'; touch /tmp/pwned #$(id)`id`\n--output=/tmp/pwned"


def fail() -> None:
    raise Error("node1: journalctl: no permission")


def answer_exec(cmd: str | list[str], **_: object) -> Result:
    """The answer of the fake node: realpath gives the path back, each other command gives nothing."""
    if isinstance(cmd, list) and cmd[0] == "realpath":
        return Result(0, cmd[-1] + "\n", "", 0.0)
    return Result(0, "", "", 0.0)


def hostile_arguments(fn: Any) -> dict[str, Any]:
    """The arguments for a tool: the node w1, a path under /etc, and HOSTILE for each other text."""
    args: dict[str, Any] = {}
    for name, p in inspect.signature(fn).parameters.items():
        hint = str(p.annotation)
        if name == "node":
            args[name] = "w1"
        elif name == "path":
            args[name] = "/etc/" + HOSTILE
        elif "list" in hint:
            args[name] = [HOSTILE]
        elif "str" in hint:
            args[name] = HOSTILE
        elif p.default is inspect.Parameter.empty:
            args[name] = 1
    return args


def iter_lines(lines: list[str]) -> Generator[str, None, None]:
    yield from lines


def counted_lines(count: int, read: list[int]) -> Generator[str, None, None]:
    """count log lines; read records each line that the caller takes."""
    for i in range(1, count + 1):
        read.append(i)
        yield f"line {i}"


class ServerTest(unittest.TestCase):
    def test_each_tool_is_offered_and_only_reads(self) -> None:
        tools = asyncio.run(build(ReadTools(mock.Mock(), ci=mock.Mock()), WriteTools(mock.Mock())).list_tools())
        self.assertEqual({t.name for t in tools}, TOOL_NAMES)
        self.assertTrue(all(t.annotations and t.annotations.read_only_hint for t in tools))

    def test_a_write_tool_only_if_allowed(self) -> None:
        server = build(ReadTools(mock.Mock()), WriteTools(mock.Mock()), ["k8s_rollout_restart"])
        tools = {t.name: t for t in asyncio.run(server.list_tools())}
        hint = tools["k8s_rollout_restart"].annotations
        self.assertTrue(hint and hint.read_only_hint is False and hint.destructive_hint)
        self.assertEqual(set(tools) - TOOL_NAMES - {"ci_build_log"}, {"k8s_rollout_restart"})

    def test_an_unknown_write_tool_stops_the_start(self) -> None:
        with self.assertRaisesRegex(ValueError, "no write tool k8s_delete; the write tools: k8s_rollout_restart"):
            build(ReadTools(mock.Mock()), WriteTools(mock.Mock()), ["k8s_delete"])

    def test_the_restart_tool(self) -> None:
        api = mock.Mock()
        out = WriteTools(api).k8s_rollout_restart("Deployment", "web", "shop")
        api.k8s.rollout_restart.assert_called_once_with("Deployment", "web", "shop")
        self.assertEqual(out, {"restarted": "Deployment/shop/web"})

    def test_no_ci_tool_without_a_concourse(self) -> None:
        tools = asyncio.run(build(ReadTools(mock.Mock()), WriteTools(mock.Mock())).list_tools())
        self.assertEqual({t.name for t in tools}, TOOL_NAMES - {"ci_build_log"})

    def test_ci_log_without_color_codes_and_only_the_tail(self) -> None:
        ci = mock.Mock()
        ci.build_log_lines.return_value = iter_lines(["\x1b[32mfetching\x1b[0m\r", "one\r", "two\r"])
        out = ReadTools(mock.Mock(), ci=ci).ci_build_log("deploy", "rollout", build_number=3, attempt=1, lines=2)
        self.assertEqual(out, {"found": True, "read": 3, "truncated": False, "log": "one\ntwo"})
        ci.build_log_lines.assert_called_once_with("deploy", "rollout", build=3, attempt=1)
        ci.build_log_lines.return_value = None
        self.assertEqual(
            ReadTools(mock.Mock(), ci=ci).ci_build_log("deploy", "rollout", build_number=9), {"found": False}
        )

    def test_ci_log_from_a_line_stops_reading(self) -> None:
        ci = mock.Mock()
        read: list[int] = []
        ci.build_log_lines.return_value = counted_lines(1000, read)
        out = ReadTools(mock.Mock(), ci=ci).ci_build_log("p", "j", build_number=1, start=10, lines=3)
        self.assertEqual(out["log"], "line 10\nline 11\nline 12")
        self.assertEqual((out["read"], len(read)), (12, 12))  # the other lines are not read

    def test_ci_log_lines_that_match(self) -> None:
        ci = mock.Mock()
        ci.build_log_lines.return_value = iter_lines(["ok", "error: disk full", "ok", "error: timeout"])
        out = ReadTools(mock.Mock(), ci=ci).ci_build_log("p", "j", build_number=1, match="error")
        self.assertEqual(out["log"], "2: error: disk full\n4: error: timeout")

    def test_event_and_node_rows(self) -> None:
        event = {
            "type": "Warning",
            "reason": "BackOff",
            "message": "restarting",
            "lastTimestamp": "t1",
            "involvedObject": {"kind": "Pod", "namespace": "ns", "name": "p"},
        }
        self.assertEqual(event_row(Event.from_raw(event))["object"], "Pod/ns/p")
        self.assertEqual(event_row(Event.from_raw(event))["count"], 1)
        node = {
            "metadata": {"name": "n1"},
            "spec": {"unschedulable": True},
            "status": {"conditions": [{"type": "Ready", "status": "True"}]},
        }
        row = node_row(node)
        self.assertEqual((row["unschedulable"], row["conditions"][0]["status"], row["taints"]), (True, "True", []))

    def test_ktest_error_goes_to_the_agent(self) -> None:
        with self.assertRaisesRegex(ToolError, "no permission"):
            ask(fail)

    def test_proc_files_of_a_wrong_form_go_to_the_agent(self) -> None:
        good_meminfo, good_loadavg = "MemTotal:  2048 kB\n", "0.1 0.2 0.3 1/2 3\n"
        for meminfo, loadavg, why in (
            ("MemTotal: lots\n", good_loadavg, "/proc/meminfo: a line of a wrong form"),
            ("no colon\n", good_loadavg, "/proc/meminfo: a line of a wrong form"),
            (good_meminfo, "0.1 0.2\n", "/proc/loadavg: a wrong form"),
        ):
            api = mock.Mock()
            api.node.return_value.name = "w1"
            api.node.return_value.file.side_effect = lambda path, m=meminfo, la=loadavg: {
                "/proc/meminfo": m,
                "/proc/loadavg": la,
            }.get(path)
            with self.subTest(meminfo=meminfo, loadavg=loadavg):
                with self.assertRaisesRegex(ToolError, why) as caught:
                    ReadTools(api).node_resources("w1")
                self.assertIsInstance(caught.exception.__cause__, JSONError)

    def test_node_resources(self) -> None:
        api = mock.Mock()
        api.node.return_value.name = "w1"
        api.node.return_value.file.side_effect = {
            "/proc/meminfo": "MemTotal:  2048 kB\nHugepagesize:    2048 kB\n",
            "/proc/loadavg": "0.1 0.2 0.3 1/2 3\n",
        }.get
        found = ReadTools(api).node_resources("w1")
        self.assertEqual(found["memory_mib"]["MemTotal"], 2)
        self.assertEqual(found["load"]["running/total"], "1/2")

    def test_a_wrong_node_name_goes_to_the_agent(self) -> None:
        api = mock.Mock()
        api.node.return_value = None
        api.nodes = []
        with self.assertRaisesRegex(ToolError, "no node 'x'"):
            ReadTools(api).node_file("x", "/etc/hostname")


class RefusalTest(unittest.TestCase):
    def test_files_that_node_file_reads(self) -> None:
        for path in ("/etc/hostname", "/proc/sys/net/ipv4/ip_forward", "/sys/class/net/eth0/mtu", "/var/log/syslog"):
            self.assertIsNone(file_refusal(path), path)

    def test_files_that_node_file_refuses(self) -> None:
        for path in (
            "etc/hostname",
            "/etc/../root/.ssh/id_ed25519",
            "/etc//hostname",
            "/root/.bashrc",
            "/home/u/.kube/config",
            "/etc/shadow",
            "/etc/sudoers.d/x",
            "/etc/ssh/ssh_host_ed25519_key",
            "/etc/kubernetes/admin.conf",
            "/etc/kubernetes/pki/ca.key",
            "/proc/1/environ",
            "/proc/self/root/root/.ssh/id_rsa",
            "/etc/app/DB_PASSWORD",
        ):
            self.assertIsNotNone(file_refusal(path), path)

    def test_a_symlink_to_a_secret_is_refused(self) -> None:
        api = mock.Mock()
        api.node.return_value.real_path.return_value = "/etc/kubernetes/admin.conf"
        with self.assertRaisesRegex(ToolError, "is /etc/kubernetes/admin.conf: the file can hold a secret"):
            ReadTools(api).node_file("n1", "/etc/link")
        api.node.return_value.file.assert_not_called()

    def test_a_long_file_is_cut(self) -> None:
        api = mock.Mock()
        api.node.return_value.real_path.return_value = "/var/log/big"
        api.node.return_value.file.return_value = "x" * 70000
        out = ReadTools(api).node_file("n1", "/var/log/big")
        self.assertEqual((out["truncated"], len(out["content"])), (True, 65536))

    def test_no_secrets_from_kubernetes(self) -> None:
        api = mock.Mock()
        with self.assertRaisesRegex(ToolError, "do not read the kind"):
            ReadTools(api).k8s_get("v1", "Secret", "x", "ns")
        with self.assertRaisesRegex(ToolError, "do not read the kind"):
            ReadTools(api).k8s_list("v1", "secret")
        api.k8s.get.assert_not_called()
        api.k8s.list.assert_not_called()

    def test_journal_text_is_literal(self) -> None:
        api = mock.Mock()
        api.node.return_value.journal.entries.return_value = Journal()
        ReadTools(api).node_journal("n1", text="a.b (c)")
        self.assertEqual(api.node.return_value.journal.entries.call_args.kwargs["grep"], r"a\.b\ \(c\)")

    def test_limits_of_the_tools(self) -> None:
        tools = ReadTools(mock.Mock())
        wrong: list[tuple[str, dict[str, Any]]] = [
            ("node_journal", {"node": "n1", "text": "x" * 201}),
            ("node_journal", {"node": "n1", "max_entries": 100000}),
            ("node_iptables", {"node": "n1", "max_rules": 0}),
            ("k8s_logs", {"namespace": "ns", "pod": "p", "tail": 0}),
        ]
        for name, kwargs in wrong:
            with self.assertRaises(ToolError, msg=f"{name} {kwargs}"):
                getattr(tools, name)(**kwargs)


class HostileInputTest(SDKTestCase):
    """Each tool gets HOSTILE for each text. No command may take it through a shell."""

    @override
    def setUp(self) -> None:
        super().setUp()
        self.answer("node_list", [SiteNode("w1", "10.0.0.1", in_cluster=True)])
        self.answer("exec", answer_exec)

    def run_each_tool(self) -> None:
        """Call each read tool with hostile values, and with only the node."""
        tools = ReadTools(self.t, ci=mock.Mock())
        for name in sorted(TOOL_NAMES):
            fn = getattr(tools, name)
            args = hostile_arguments(fn)
            for kwargs in (args, {k: v for k, v in args.items() if k == "node"}):
                with contextlib.suppress(Exception):
                    fn(**kwargs)

    def test_read_tools_only_read(self) -> None:
        self.run_each_tool()
        self.assertLessEqual(set(self.methods()), READ_CLIENT_METHODS)
        for cmd in (p["cmd"] for m, p in self.calls if m == "exec"):
            if cmd == CLOCK:
                continue
            words = cmd if isinstance(cmd, list) else cmd.split()
            self.assertTrue(any(words[: len(c)] == c for c in READ_COMMANDS), cmd)
            self.assertFalse(any(w.startswith(JOURNAL_WRITES) for w in words), cmd)
            if isinstance(cmd, str):  # a shell command: one program, no other command after it
                self.assertFalse(set(cmd) & set(";|&`$<>()"), cmd)

    def test_no_value_of_the_agent_reaches_a_shell(self) -> None:
        self.run_each_tool()
        commands = [p["cmd"] for m, p in self.calls if m == "exec"]
        self.assertTrue(any("pwned" in " ".join(c) for c in commands if isinstance(c, list)))
        for cmd in commands:
            if isinstance(cmd, str):
                self.assertNotIn("pwned", cmd)

    def test_a_value_of_a_wrong_form_goes_to_the_agent(self) -> None:
        with self.assertRaisesRegex(ToolError, "not a systemd unit name"):
            ReadTools(self.t).node_journal("w1", units=["kubelet; id"])
        self.assertNotIn("exec", self.methods())


if __name__ == "__main__":
    unittest.main()
