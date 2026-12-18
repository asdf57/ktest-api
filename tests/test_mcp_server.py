"""The MCP server: the tools of a role, the errors of a tool, and the check of a role that only reads."""

import asyncio
import re
import unittest
from dataclasses import dataclass
from typing import Any
from unittest import mock

from mcp.server.mcpserver.exceptions import ToolError

from ktest_api import KtestError
from ktest_api import mcp_server
from ktest_api import Json
from ktest_api.mcp_server import TOOLS, Tools, ask, build, check_read_only, event_row, node_row
from ktest_api.scope import ROLES, Scope


TOOL_METHODS = {name: fn for name, fn in vars(Tools).items() if not name.startswith("_")}


def tool_names(scopes: frozenset[Scope]) -> dict[str, bool | None]:
    """The tools of a server with these scopes, and their read-only hint."""
    tools = asyncio.run(build(Tools(mock.Mock(), ci=mock.Mock()), scopes).list_tools())
    return {t.name: t.annotations.read_only_hint if t.annotations else None for t in tools}


def fail() -> None:
    raise KtestError("node1: journalctl: no permission")


@dataclass
class FakeResult:
    ok: bool


class FakeNode:
    def __init__(self, name: str, up: bool, sudo: bool) -> None:
        self.name, self.up, self.sudo = name, up, sudo

    def reachable(self) -> bool:
        return self.up

    def run(self, cmd: str, check: bool = True) -> FakeResult:
        assert cmd == "sudo -n true" and not check
        return FakeResult(self.sudo)


class FakeNodes(list[FakeNode]):
    def run(self, fn: Any) -> list[Any]:
        return [fn(n) for n in self]


def session(*nodes: FakeNode) -> mock.Mock:
    return mock.Mock(nodes=FakeNodes(nodes))


class MCPServerTest(unittest.TestCase):
    def test_readonly_role_has_each_read_tool(self) -> None:
        tools = tool_names(ROLES["readonly"])
        self.assertEqual(set(tools), set(TOOL_METHODS))
        self.assertTrue(all(tools.values()))

    def test_role_without_read_has_only_nodes(self) -> None:
        self.assertEqual(set(tool_names(frozenset({Scope.RUN}))), {"nodes"})

    def test_no_ci_tool_without_a_concourse(self) -> None:
        tools = asyncio.run(build(Tools(mock.Mock()), ROLES["readonly"]).list_tools())
        self.assertNotIn("ci_build_log", {t.name for t in tools})

    def test_ci_log_without_color_codes_and_only_the_tail(self) -> None:
        ci = mock.Mock()
        ci.build_log.return_value = "\x1b[32mfetching\x1b[0m\r\none\r\ntwo\r\n"
        out = Tools(mock.Mock(), ci=ci).ci_build_log("deploy", "rollout", build_number=3, attempt=1, tail_lines=2)
        self.assertEqual(out, {"found": True, "lines": 3, "log": "one\ntwo"})
        ci.build_log.assert_called_once_with("deploy", "rollout", build=3, attempt=1)
        ci.build_log.return_value = None
        self.assertEqual(Tools(mock.Mock(), ci=ci).ci_build_log("deploy", "rollout", build_number=9), {"found": False})

    def test_each_tool_has_a_method(self) -> None:
        self.assertEqual({fn for name, fn in TOOL_METHODS.items() if name != "nodes"}, {tool for tool, _ in TOOLS})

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

    def test_a_bad_regexp_goes_to_the_agent(self) -> None:
        api = mock.Mock()
        api.node.return_value.processes.side_effect = re.compile
        with self.assertRaisesRegex(ToolError, "missing \\)"):
            Tools(api).node_processes("n1", "(kubelet")

    def test_read_only_session_passes(self) -> None:
        api = session(FakeNode("n1", up=True, sudo=False), FakeNode("n2", up=False, sudo=True))
        with mock.patch.object(mcp_server, "k8s_allowed", return_value=False):
            check_read_only(api)
        api.log.assert_called_once_with("n2: does not answer; sudo is not checked")

    def test_sudo_stops_the_start(self) -> None:
        api = session(FakeNode("n1", up=True, sudo=True))
        with mock.patch.object(mcp_server, "k8s_allowed", return_value=False):
            with self.assertRaisesRegex(RuntimeError, "n1: sudo works"):
                check_read_only(api)

    def test_kubernetes_write_stops_the_start(self) -> None:
        api = session(FakeNode("n1", up=True, sudo=False))
        with mock.patch.object(mcp_server, "k8s_allowed", side_effect=lambda verb, res, sub: res == "secrets"):
            with self.assertRaisesRegex(RuntimeError, "context can get secrets"):
                check_read_only(api)


if __name__ == "__main__":
    unittest.main()
