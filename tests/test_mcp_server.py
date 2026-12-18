"""The MCP server: its tools, the values that they refuse, and the commands that they send."""

import asyncio
import contextlib
import inspect
import unittest
from typing import Any, override
from unittest import mock

from _fake import SDKTestCase
from mcp.server.mcpserver.exceptions import ToolError

from ktest_api import Json, KtestError, Result
from ktest_api._api import Journal
from ktest_api.engine.site import Node as SiteNode
from ktest_api.mcp_server import Tools, ask, build, event_row, file_refusal, node_row

TOOL_NAMES = {name for name in vars(Tools) if not name.startswith("_")}

# A value that does harm if a shell runs it, or if a program takes it as an option.
HOSTILE = "x'; touch /tmp/pwned #$(id)`id`\n--output=/tmp/pwned"


def fail() -> None:
    raise KtestError("node1: journalctl: no permission")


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


class ServerTest(unittest.TestCase):
    def test_each_tool_is_offered_and_only_reads(self) -> None:
        tools = asyncio.run(build(Tools(mock.Mock(), ci=mock.Mock())).list_tools())
        self.assertEqual({t.name for t in tools}, TOOL_NAMES)
        self.assertTrue(all(t.annotations and t.annotations.read_only_hint for t in tools))

    def test_no_ci_tool_without_a_concourse(self) -> None:
        tools = asyncio.run(build(Tools(mock.Mock())).list_tools())
        self.assertEqual({t.name for t in tools}, TOOL_NAMES - {"ci_build_log"})

    def test_ci_log_without_color_codes_and_only_the_tail(self) -> None:
        ci = mock.Mock()
        ci.build_log.return_value = "\x1b[32mfetching\x1b[0m\r\none\r\ntwo\r\n"
        out = Tools(mock.Mock(), ci=ci).ci_build_log("deploy", "rollout", build_number=3, attempt=1, tail_lines=2)
        self.assertEqual(out, {"found": True, "lines": 3, "log": "one\ntwo"})
        ci.build_log.assert_called_once_with("deploy", "rollout", build=3, attempt=1)
        ci.build_log.return_value = None
        self.assertEqual(Tools(mock.Mock(), ci=ci).ci_build_log("deploy", "rollout", build_number=9), {"found": False})

    def test_event_and_node_rows(self) -> None:
        event = Json(
            {
                "type": "Warning",
                "reason": "BackOff",
                "message": "restarting",
                "lastTimestamp": "t1",
                "involvedObject": {"kind": "Pod", "namespace": "ns", "name": "p"},
            }
        )
        self.assertEqual(event_row(event)["object"], "Pod/ns/p")
        self.assertEqual(event_row(event)["count"], 1)
        node = Json(
            {
                "metadata": {"name": "n1"},
                "spec": {"unschedulable": True},
                "status": {"conditions": [{"type": "Ready", "status": "True"}]},
            }
        )
        row = node_row(node)
        self.assertEqual((row["unschedulable"], row["conditions"][0]["status"], row["taints"]), (True, "True", []))

    def test_ktest_error_goes_to_the_agent(self) -> None:
        with self.assertRaisesRegex(ToolError, "no permission"):
            ask(fail)

    def test_a_wrong_node_name_goes_to_the_agent(self) -> None:
        api = mock.Mock()
        api.node.side_effect = KeyError("no node 'x'")
        with self.assertRaisesRegex(ToolError, "no node 'x'"):
            Tools(api).node_file("x", "/etc/hostname")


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
            Tools(api).node_file("n1", "/etc/link")
        api.node.return_value.file.assert_not_called()

    def test_a_long_file_is_cut(self) -> None:
        api = mock.Mock()
        api.node.return_value.real_path.return_value = "/var/log/big"
        api.node.return_value.file.return_value = "x" * 70000
        out = Tools(api).node_file("n1", "/var/log/big")
        self.assertEqual((out["truncated"], len(out["content"])), (True, 65536))

    def test_no_secrets_from_kubernetes(self) -> None:
        api = mock.Mock()
        with self.assertRaisesRegex(ToolError, "do not read the kind"):
            Tools(api).k8s_get("v1", "Secret", "x", "ns")
        with self.assertRaisesRegex(ToolError, "do not read the kind"):
            Tools(api).k8s_list("v1", "secret")
        api.k8s.get.assert_not_called()
        api.k8s.list.assert_not_called()

    def test_journal_text_is_literal(self) -> None:
        api = mock.Mock()
        api.node.return_value.journal.return_value = Journal()
        Tools(api).node_journal("n1", text="a.b (c)")
        self.assertEqual(api.node.return_value.journal.call_args.kwargs["grep"], r"a\.b\ \(c\)")

    def test_limits_of_the_tools(self) -> None:
        tools = Tools(mock.Mock())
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

    def test_no_value_of_the_agent_reaches_a_shell(self) -> None:
        tools = Tools(self.t, ci=mock.Mock())
        for name in sorted(TOOL_NAMES):
            fn = getattr(tools, name)
            with contextlib.suppress(Exception):
                fn(**hostile_arguments(fn))
        commands = [p["cmd"] for m, p in self.calls if m == "exec"]
        self.assertTrue(any("pwned" in " ".join(c) for c in commands if isinstance(c, list)))
        for cmd in commands:
            if isinstance(cmd, str):
                self.assertNotIn("pwned", cmd)

    def test_a_value_of_a_wrong_form_goes_to_the_agent(self) -> None:
        with self.assertRaisesRegex(ToolError, "not a systemd unit name"):
            Tools(self.t).node_journal("w1", units=["kubelet; id"])
        self.assertNotIn("exec", self.methods())


if __name__ == "__main__":
    unittest.main()
