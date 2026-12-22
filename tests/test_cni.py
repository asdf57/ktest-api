"""node.cni_configs(): the CNI configuration files of /etc/cni/net.d, against the file of a kind node (kindnet)."""

from pathlib import Path
from typing import Any, override

from _fake import SDKTestCase, fake_platform

from ktest_api import CniConfig, CommandFailed, JSONError, Limits, Refused, Result
from ktest_api._inventory import Node as SiteNode

NODES = [SiteNode("w1", "10.0.0.1", in_cluster=True)]
KINDNET = (Path(__file__).parent / "fixtures" / "node" / "cni-kindnet.conflist").read_text()
FILES = {
    "10-kindnet.conflist": KINDNET,
    "05-bridge.conf": '{"cniVersion": "1.0.0", "name": "br", "type": "bridge"}',
    "99-loopback.json": '{"type": "loopback"}',
}
LISTED = "README\n10-kindnet.conflist\n99-loopback.json\n05-bridge.conf\nold.conflist.bak\n"


def ok(stdout: str = "") -> Result:
    return Result(0, stdout, "", 0.0)


def node_answer(cmd: Any = ("",), **_: Any) -> Result:
    """find lists LISTED; cat gives the file of FILES."""
    if cmd[:1] == ["find"]:
        return ok(LISTED)
    if cmd[:2] == ["cat", "--"]:
        return ok(FILES[cmd[2].rsplit("/", 1)[1]])
    return ok()


class CniTest(SDKTestCase):
    @override
    def setUp(self) -> None:
        super().setUp()
        self.answer("node_list", NODES)
        self.answer("exec", node_answer)

    def test_the_files_in_the_order_of_their_names(self) -> None:
        found = self.node_named("w1").cni_configs()
        self.assertEqual(
            found,
            [
                CniConfig("/etc/cni/net.d/05-bridge.conf", "br", "1.0.0", ["bridge"]),
                CniConfig("/etc/cni/net.d/10-kindnet.conflist", "kindnet", "0.3.1", ["ptp", "portmap"]),
                CniConfig("/etc/cni/net.d/99-loopback.json", "", "", ["loopback"]),
            ],
        )
        assert found is not None
        self.assertIsNone(found[0].raw)
        find = next(c for m, c in self.calls if m == "exec")
        self.assertEqual(
            find["cmd"],
            ["find", "-L", "/etc/cni/net.d", "-mindepth", "1", "-maxdepth", "1", "!", "-type", "d", "-printf", "%f\n"],
        )
        self.assertTrue(all(c["sudo"] for m, c in self.calls if m == "exec"))

    def test_raw_holds_the_json_object(self) -> None:
        found = self.node_named("w1").cni_configs(sudo=False, raw=True)
        assert found is not None
        self.assertEqual(
            found[1].raw and found[1].raw.get("plugins", [])[1],
            {"type": "portmap", "capabilities": {"portMappings": True}},
        )
        self.assertFalse(any(c["sudo"] for m, c in self.calls if m == "exec"))

    def test_a_missing_directory_is_none_and_an_empty_one_is_empty(self) -> None:
        missing = Result(1, "", "find: '/etc/cni/net.d': No such file or directory\n", 0.0)
        self.answer("exec", lambda cmd=("",), **_: missing if cmd[0] in ("find", "stat") else ok())
        self.assertIsNone(self.node_named("w1").cni_configs())
        self.answer("exec", ok(""))
        self.assertEqual(self.node_named("w1").cni_configs(), [])

    def test_a_file_that_goes_away_during_the_list_is_not_a_missing_directory(self) -> None:
        gone = Result(1, "", "find: '/etc/cni/net.d/x.conf': No such file or directory\n", 0.0)
        self.answer("exec", lambda cmd=("",), **_: gone if cmd[0] == "find" else ok())
        with self.assertRaises(CommandFailed):
            self.node_named("w1").cni_configs()

    def test_no_access_raises_command_failed(self) -> None:
        self.answer("exec", Result(1, "", "find: '/etc/cni/net.d': Permission denied\n", 0.0))
        with self.assertRaisesRegex(CommandFailed, "Permission denied"):
            self.node_named("w1").cni_configs(sudo=False)

    def test_a_file_of_a_wrong_form_raises_json_error(self) -> None:
        for name, text in (
            ("a.conflist", "not json"),
            ("a.conflist", "[]"),
            ("a.conflist", '{"name": "x"}'),
            ("a.conflist", '{"plugins": []}'),
            ("a.conflist", '{"plugins": [{"type": ""}]}'),
            ("a.conf", '{"name": "x"}'),
        ):
            self.answer("exec", lambda cmd=("",), n=name, t=text, **_: ok(n + "\n") if cmd[0] == "find" else ok(t))
            with self.subTest(name=name, text=text), self.assertRaises(JSONError):
                self.node_named("w1").cni_configs()

    def test_the_file_limits_apply_to_each_file(self) -> None:
        node = fake_platform(self.fake, Limits(allowed_file_paths=("/etc/cni/net.d/1*",))).node("w1")
        assert node is not None
        self.answer(
            "exec", lambda cmd=("",), **kw: ok(cmd[-1] + "\n") if cmd[0] == "realpath" else node_answer(cmd, **kw)
        )
        with self.assertRaisesRegex(Refused, "05-bridge.conf"):
            node.cni_configs()
