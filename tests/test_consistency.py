"""Regression tests for cross-module consistency: mechanics, return values, validation, and exceptions."""

import ast
import hashlib
import inspect
import io
import json
import math
import pathlib
import tarfile
import tempfile
import threading
import unittest
from typing import Any
from unittest import mock

import httpx
import urllib3
from _fake import Fake, fake_platform

import ktest_api
from ktest_api import (
    Ansible,
    CommandFailed,
    DebError,
    Device,
    Event,
    InvalidValue,
    JSONError,
    KubeError,
    KubeletConfig,
    Kubernetes,
    Limits,
    NetNS,
    Nodes,
    NotFound,
    Platform,
    Pod,
    Refused,
    Result,
    ServiceEndpoints,
    Unreachable,
    WaitResult,
    WaitTimeout,
    Workload,
    _http,
    _json,
    _ssh,
    _values,
    seconds,
)
from ktest_api._inventory import Node as SiteNode
from ktest_api._inventory import _well_formed, ssh_options
from ktest_api._kube import Client as KubeClient
from ktest_api._kube import decode, has_more
from ktest_api._proc import Deadline
from ktest_api.concourse import Concourse, LogLines
from ktest_api.cri import (
    Container,
    Sandbox,
    _epoch,
    parse_containers,
    parse_images,
    parse_sandboxes,
    parse_stats,
)
from ktest_api.deb import Version, _path, parse_apt_history
from ktest_api.device import _vf, parse_devices, parse_mstconfig, read_devices, run_on_device
from ktest_api.journal import parse_journal_boots
from ktest_api.kernel import parse_modules
from ktest_api.net import Interface, Probe, Target, TcState, _neighbor, _route
from ktest_api.node import _mountinfo
from ktest_api.osb import Osb
from ktest_api.registry import _scan


def _node(fake: Fake | None = None, limits: Limits | None = None) -> Any:
    f = fake or Fake()
    f.answers["node_list"] = lambda **_: [SiteNode("w1", "10.0.0.1", in_cluster=True)]
    node = fake_platform(f, limits).node("w1")
    assert node is not None
    return node


class CoreConsistencyTest(unittest.TestCase):
    def test_ssh_matches_openssh_mux_proctitle(self) -> None:
        tag = "ControlPath=/tmp/ktest-api-abc/"
        self.assertTrue(_ssh._is_ssh_match(["ssh: /tmp/ktest-api-abc/w1.sock [mux]", ""], tag))  # noqa: SLF001
        self.assertFalse(_ssh._is_ssh_match(["ssh: /tmp/other/w1.sock [mux]", ""], tag))  # noqa: SLF001
        self.assertFalse(_ssh._is_ssh_match(["python3", "/tmp/ktest-api-abc/w1.sock"], tag))  # noqa: SLF001

    def test_ssh_rejects_bad_cmd_and_surrogate_stdin(self) -> None:
        client = _ssh.Client()
        spec = SiteNode("w1", "10.0.0.1")
        with self.assertRaises(TypeError):
            client.run(Deadline(1), spec, ("uname",), False)  # ty: ignore[invalid-argument-type]
        with self.assertRaises(InvalidValue):
            client.run(Deadline(1), spec, [], False)
        with self.assertRaises(InvalidValue):
            client.run(Deadline(1), spec, ["true"], False, stdin="\ud800")

    def test_wait_timeout_handles_non_json_state(self) -> None:
        err = WaitTimeout("x", WaitResult(False, 1.0, {"bad": {1, 2}, "bytes": b"hi"}))
        self.assertIn("x not reached", str(err))

    def test_http_errors_catches_invalid_url_stream_error_and_unicode(self) -> None:
        for exc in (httpx.InvalidURL("bad"), httpx.StreamClosed(), UnicodeEncodeError("utf-8", "\ud800", 0, 1, "bad")):
            with self.assertRaises(DebError) as caught:
                with _http.errors("GET http://bad", DebError):
                    raise exc
            self.assertEqual(caught.exception.code, 0)

    def test_infinity_is_rejected_everywhere(self) -> None:
        for bad in (float("inf"), "inf", "1e999"):
            with self.assertRaises(InvalidValue):
                seconds(bad)
        with self.assertRaises(InvalidValue):
            _values.real_number(float("inf"), "x")
        with self.assertRaises(InvalidValue):
            Limits(max_seconds=float("inf"))
        for bad_num in (float("inf"), float("nan")):
            with self.assertRaises(InvalidValue):
                _json.plain({"a": bad_num})

    def test_limits_path_helpers_validate_arguments(self) -> None:
        lim = Limits()
        with self.assertRaises(TypeError):
            lim.path_patterns(123)  # ty: ignore[invalid-argument-type]
        with self.assertRaises(InvalidValue):
            lim.path_patterns("bad")  # ty: ignore[invalid-argument-type]
        with self.assertRaises(TypeError):
            lim.path_refusal(123, "allowed_file_paths")  # ty: ignore[invalid-argument-type]


class KubeAndWaitConsistencyTest(unittest.TestCase):
    def test_urllib3_max_retry_timeout_becomes_wait_timeout(self) -> None:
        c = KubeClient.__new__(KubeClient)
        c.limits = Limits()
        c.host = "https://fake"
        c._api = mock.MagicMock()  # noqa: SLF001
        c._api.param_serialize.return_value = ("GET", "https://fake/api/v1/nodes", {}, None, None)  # noqa: SLF001
        pool = urllib3.HTTPConnectionPool("fake", 443)
        reason = urllib3.exceptions.ReadTimeoutError(pool, "/api/v1/nodes", "timed out")
        c._api.call_api.side_effect = urllib3.exceptions.MaxRetryError(pool, "/api/v1/nodes", reason)  # noqa: SLF001
        with self.assertRaises(WaitTimeout):
            c.request_bytes(Deadline(), "GET", "/api/v1/nodes")

    def test_kube_non_mapping_yaml_and_nul_path_and_surrogate_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            cfg = pathlib.Path(d) / "kubeconfig"
            cfg.write_text("just a string\n")
            with self.assertRaises(KubeError):
                Kubernetes(str(cfg))
        with self.assertRaises(InvalidValue):
            Kubernetes("/tmp/a\x00b")
        with self.assertRaises(InvalidValue):
            decode(json.dumps({"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "a\ud800"}}))
        with self.assertRaises(JSONError):
            has_more({"metadata": "bad"})
        with self.assertRaises(JSONError):
            has_more({"metadata": {"remainingItemCount": True}})

    def test_service_endpoints_refuses_missing_endpointslice_before_any_request(self) -> None:
        fake = Fake()
        fake.answers["node_list"] = lambda **_: [SiteNode("w1", "10.0.0.1", in_cluster=True)]
        p = fake_platform(fake, Limits(kinds=frozenset({"Service"})))
        fake.calls.clear()
        with self.assertRaisesRegex(Refused, "EndpointSlice"):
            p.k8s.service_endpoints("n", "svc")
        self.assertEqual(fake.calls, [])

    def test_kube_from_raw_edge_cases(self) -> None:
        w = Workload.from_raw({"kind": "Deployment", "metadata": {"name": "a"}, "spec": {"replicas": None}})
        self.assertEqual(w.desired, 1)
        with self.assertRaises(JSONError):
            KubeletConfig.from_raw("w1", {"kubeletconfig": {"featureGates": {"A": None}}})
        with self.assertRaises(JSONError):
            ServiceEndpoints.from_raw(
                {"metadata": {"name": "s"}, "spec": {"ports": [{"port": 80, "nodePort": False}]}}, []
            )
        with self.assertRaises(JSONError):
            Event.from_raw({"metadata": {"name": "e"}, "count": False})

    def test_platform_validates_before_calling_k8s_nodes(self) -> None:
        with (
            mock.patch.object(Kubernetes, "nodes") as nodes_call,
            self.assertRaises(NotFound),
        ):
            Platform(inventory="/nonexistent/hosts.yaml", kubeconfig="/nonexistent/kubeconfig")
        nodes_call.assert_not_called()

    def test_wait_node_ready_keeps_earlier_error_and_until_respects_stopping(self) -> None:
        fake = Fake()
        fake.answers["node_list"] = lambda **_: [SiteNode("w1", "10.0.0.1", in_cluster=True)]
        errors = iter([Unreachable("api down"), WaitTimeout("x", WaitResult(False, 0.0, "not sent"))])
        fake.answers["k8s_get"] = lambda **_: _raise(next(errors, Unreachable("api down")))
        p = fake_platform(fake)
        res = p.wait.node_ready("w1", timeout=0.02, check=False)
        self.assertFalse(res.ok)
        self.assertIn("api down", str(res.state))

        stop = threading.Event()

        def stop_during_fn() -> bool:
            stop.set()
            return False

        self.assertIsNone(p.wait.until(stop_during_fn, timeout=0, interval=0.01, stopping=stop))


class NetworkAndDeviceConsistencyTest(unittest.TestCase):
    def test_raise_if_gone_ignores_allowed_file_paths(self) -> None:
        fake = Fake()
        fake.answers["exec"] = lambda cmd, **_: (
            Result(1, "", "find: '/sys/class/net/lo/device': No such file or directory", 0.0)
            if cmd[0] == "find"
            else Result(0, "", "", 0.0)
        )
        node = _node(fake, Limits(allowed_file_paths=("/etc/hosts",)))
        eth = Interface("lo", "", None, 65536, True, [], "", None, node.netns)
        self.assertIsNone(eth.device())

    def test_devlink_raises_not_found_for_gone_pci_device_and_127_is_command_failed(self) -> None:
        fake = Fake()
        fake.answers["exec"] = lambda cmd, **_: (
            Result(0, '{"dev": {}}', "", 0.0)
            if cmd[0] == "devlink"
            else Result(1, "", "stat: cannot statx: No such file or directory", 0.0)
        )
        node = _node(fake)
        dev = Device(node=node, address="0000:3b:00.0", bus="pci", driver="mlx5_core", role="pf", numa_node=None)
        with self.assertRaises(NotFound):
            dev.devlink_info()
        with self.assertRaises(NotFound):
            dev.devlink_params()

        fake.answers["exec"] = lambda cmd, **_: (
            Result(127, "", "not found", 0.0) if cmd[0] == "devlink" else Result(1, "", "stat: No such file", 0.0)
        )
        with self.assertRaises(CommandFailed):
            run_on_device(node, ["devlink", "dev", "show"], "/sys/bus/pci/devices/0000:3b:00.0", "dev")

    def test_read_devices_rejects_negative_rc_and_checks_raw(self) -> None:
        fake = Fake()
        fake.answers["exec"] = lambda cmd, **_: (
            Result(0, "/sys/bus/pci/devices/0000:3b:00.0\t\n", "", 0.0) if cmd[0] == "find" else Result(-1, "", "", 0.0)
        )
        node = _node(fake)
        with self.assertRaises(CommandFailed):
            read_devices(node, ["/sys/bus/pci/devices/0000:3b:00.0"])
        with self.assertRaises(TypeError):
            read_devices(node, [], raw="yes")  # ty: ignore[invalid-argument-type]
        with self.assertRaises(TypeError):
            parse_devices(node, [], "", "", raw="yes")  # ty: ignore[invalid-argument-type]
        with self.assertRaises(TypeError):
            parse_mstconfig("Configurations:\n", raw="yes")  # ty: ignore[invalid-argument-type]

    def test_feature_underscores_and_default_route_asked_state(self) -> None:
        self.assertEqual(_values.feature_name("tx-udp_tnl-segmentation"), "tx-udp_tnl-segmentation")
        fake = Fake()
        fake.answers["exec"] = lambda cmd, **_: Result(
            0, json.dumps([{"dst": "default", "gateway": "10.0.0.1", "dev": "eth0"}]), "", 0.0
        )
        node = _node(fake)
        handle = node.netns.add_route("0.0.0.0/0", via="10.0.0.1")
        self.assertFalse(
            any(p["cmd"][:3] == ["ip", "-4", "route"] and "add" in p["cmd"] for m, p in fake.calls if m == "exec")
        )
        handle.undo()

    def test_netns_validation_pod_dns_ipv6_mtu_and_tc_type_error(self) -> None:
        fake = Fake()
        node = _node(fake)
        pod = Pod.from_raw({"metadata": {"name": "a", "namespace": "n", "uid": "u"}, "spec": {"nodeName": "w1"}})
        with self.assertRaises(InvalidValue):
            NetNS(node, pod=pod, pid=1)
        pod_ns = NetNS(node, pod=pod)
        fake.calls.clear()
        with self.assertRaises(InvalidValue):
            pod_ns.run(["true"], timeout="bad")
        with self.assertRaises(InvalidValue):
            pod_ns.run(["a\x00b"])
        self.assertEqual(fake.calls, [])

        # Pod DNS raises NotFound when nsenter reports NO_NETNS_PROCESS
        fake.answers["exec"] = lambda cmd, **_: (
            Result(
                0,
                json.dumps(
                    {
                        "items": [
                            {
                                "id": "s1",
                                "state": 0,
                                "createdAt": "10",
                                "metadata": {"name": "a", "namespace": "n", "uid": "u"},
                            }
                        ]
                    }
                ),
                "",
                0.0,
            )
            if cmd[:2] == ["crictl", "pods"]
            else Result(0, json.dumps({"status": {"id": "s1", "state": 0}, "info": {"pid": 42}}), "", 0.0)
            if cmd[:2] == ["crictl", "inspectp"]
            else Result(0, "1000.0\n", "", 0.0)
            if cmd[0] == "date"
            else Result(0, "10.0 20.0\n", "", 0.0)
            if cmd[0] == "cat"
            else Result(1, "", "nsenter: cannot open /proc/42/ns/net: No such file or directory\n", 0.0)
        )
        with self.assertRaises(NotFound):
            pod_ns.dns("example.com", server="10.96.0.10")

        # IPv6 expect_mtu uses 48-byte overhead
        fake.calls.clear()
        fake.answers["exec"] = lambda cmd, **_: (
            Result(0, "[]", "", 0.0)
            if cmd[0] == "ip"
            else Result(
                0,
                "3 packets transmitted, 3 received, 0% packet loss\nrtt min/avg/max/mdev = 0.1/0.2/0.3/0.1 ms\n",
                "",
                0.0,
            )
        )
        Probe(node.netns, Target(None, "2001:db8::1")).run().expect_mtu(1500)
        pings = [p["cmd"] for m, p in fake.calls if m == "exec" and p["cmd"][0] == "ping" and "-s" in p["cmd"]]
        self.assertEqual(pings[0][pings[0].index("-s") + 1], "1452")

        # TcState.find raises TypeError for non-str direction
        tc = TcState(node.netns, "eth0", [], {"ingress": [], "egress": []})
        with self.assertRaises(TypeError):
            tc.find(123)  # ty: ignore[invalid-argument-type]

        # JSON bool-as-int and non-list fields don't leak bare TypeError
        self.assertIsNone(_route("w1", {"dst": "10.0.0.0/24", "metric": True, "flags": 123}).metric)
        self.assertEqual(_neighbor("w1", {"dst": "10.0.0.1", "state": 123}).states, [])
        with self.assertRaises(JSONError):
            _vf({"vf": True}, {})

    def test_interface_link_and_stats_edge_cases(self) -> None:
        fake = Fake()
        node = _node(fake)
        eth = Interface("eth0", "", None, 1500, True, [], "", None, node.netns)
        fake.answers["exec"] = lambda **_: Result(1, "", "Cannot get device settings: Operation not supported\n", 0.0)
        self.assertIsNone(eth.link())
        fake.answers["exec"] = lambda **_: Result(0, "Auto-negotiation: Unknown!\nLink detected: yes\n", "", 0.0)
        info = eth.link()
        assert info is not None
        self.assertIsNone(info.autoneg)
        fake.answers["exec"] = lambda cmd, **_: (
            Result(0, json.dumps([{"ifname": "eth0", "stats64": {"rx": {"bytes": 1}, "tx": {"bytes": 2}}}]), "", 0.0)
            if cmd[0] == "ip"
            else Result(0, "NIC statistics:\n     rx: --5\n     tx: ²\n", "", 0.0)
        )
        with self.assertRaises(JSONError):
            eth.stats()


class NodeSystemdJournalCriConsistencyTest(unittest.TestCase):
    def test_grep_files_rc2_empty_stderr_and_pull_127_and_replace_file_cleanup(self) -> None:
        fake = Fake()
        node = _node(fake)
        fake.answers["exec"] = lambda **_: Result(2, "", "", 0.0)
        with self.assertRaises(CommandFailed):
            node.sysctl(["net.ipv4.ip_forward"])

        fake.answers["exec"] = lambda cmd, **_: (
            Result(127, "", "tar: not found", 0.0) if cmd[0] == "tar" else Result(1, "", "No such file", 0.0)
        )
        with self.assertRaises(CommandFailed):
            node.pull("/etc/missing", "/tmp/out")

        # replace_file cleans up both new and orig on mv failure, and rejects trailing /
        with self.assertRaises(InvalidValue):
            node.replace_file("/etc/", b"x")
        sha = hashlib.sha256(b"abc").hexdigest()
        fake.calls.clear()
        fake.answers["exec"] = lambda cmd, **_: (
            Result(1, "", "", 0.0)
            if cmd[0] == "grep"
            else Result(1, "", "No such file", 0.0)
            if cmd[:2] == ["stat", "-L"] and ".ktest-orig" in cmd[-1]
            else Result(0, f"{sha}  /etc/.hosts.ktest-new\n", "", 0.0)
            if cmd[0] == "sha256sum"
            else Result(1, "", "mv failed", 0.0)
            if cmd[0] == "mv"
            else Result(0, "", "", 0.0)
        )
        with self.assertRaises(CommandFailed):
            node.replace_file("/etc/hosts", b"abc")
        rms = [p["cmd"] for m, p in fake.calls if m == "exec" and p["cmd"][0] == "rm"]
        self.assertEqual(rms, [["rm", "-f", "--", "/etc/.hosts.ktest-new", "/etc/.hosts.ktest-orig"]])

    def test_nodes_init_and_node_run_validation(self) -> None:
        with self.assertRaises(TypeError):
            Nodes("/nonexistent", limits="bad")  # ty: ignore[invalid-argument-type]
        with self.assertRaises(TypeError):
            Nodes("/nonexistent", ssh_options="ProxyJump=x")
        node = _node()
        with self.assertRaises(TypeError):
            node.run(("uname",))
        with self.assertRaises(TypeError):
            node.run("true", stdin=123)

    def test_systemd_boot_timeline_corrupt_timestamp_and_validation_order(self) -> None:
        fake = Fake()
        node = _node(fake, Limits(allowed_file_paths=()))
        with self.assertRaises(InvalidValue):
            node.systemd.boot_timeline(files=["/etc/hosts"], processes=[""])
        with self.assertRaises(InvalidValue):
            node.systemd.boot_timeline(files=["/etc/hosts"], processes=["a\x00b"])

        node2 = _node(fake)
        fake.answers["exec"] = lambda cmd, **_: (
            Result(0, "b1\n10.0 20.0\nbtime 1000\n", "", 0.0)
            if cmd[0] == "cat"
            else Result(0, "UserspaceTimestampMonotonic=bad\nFinishTimestampMonotonic=0\n", "", 0.0)
        )
        with self.assertRaises(JSONError):
            node2.systemd.boot_timeline()

    def test_journal_and_unicode_digit_parsers(self) -> None:
        fake = Fake()
        node = _node(fake)
        with self.assertRaises(TypeError):
            node.journal.entries(since=True)
        with self.assertRaises(InvalidValue):
            node.journal.entries(since=math.nan)
        with self.assertRaises(InvalidValue):
            node.journal.entries(since=math.inf)
        with self.assertRaises(InvalidValue):
            node.journal.entries(since=1.0, identifiers=["a\x00b"])
        self.assertEqual([c for c in fake.calls if c[0] == "exec"], [])

        # PCRE2 fallback applies tail after Python filtering and handles optional capture groups
        entry1 = json.dumps({"__MONOTONIC_TIMESTAMP": "1000000", "__REALTIME_TIMESTAMP": "1000000", "MESSAGE": "baz"})
        entry2 = json.dumps({"__MONOTONIC_TIMESTAMP": "2000000", "__REALTIME_TIMESTAMP": "2000000", "MESSAGE": "other"})
        seen_cmds: list[list[str]] = []

        def jexec(cmd: list[str], **_: object) -> Result:
            seen_cmds.append(cmd)
            if "-g" in cmd:
                return Result(1, "", "journalctl: Compiled without pattern matching support\n", 0.0)
            return Result(0, f"{entry1}\n{entry2}\n", "", 0.0)

        fake.answers["exec"] = jexec
        j = node.journal.entries(match="baz", group=r"foo(bar)?|baz", tail=1)
        assert j is not None
        self.assertEqual(len(j.entries), 1)
        self.assertEqual(j.groups, {"baz": 1})
        self.assertNotIn("-n", seen_cmds[-1])

        with self.assertRaises(JSONError):
            parse_journal_boots("--1 b1 Sun 2026-12-13 21:54:54 UTC Sun 2026-12-13 23:33:10 UTC\n")
        with self.assertRaises(JSONError):
            parse_journal_boots("² b1 Sun 2026-12-13 21:54:54 UTC Sun 2026-12-13 23:33:10 UTC\n")
        with self.assertRaises(JSONError):
            _mountinfo("² 1 8:1 / / rw - ext4 /dev/sda1 rw\n")
        with self.assertRaises(JSONError):
            parse_modules("mod ² 0 - Live 0x0\n")

    def test_cri_container_vs_sandbox_and_epoch_and_raw(self) -> None:
        node = _node()
        sandbox = Sandbox("s1", "p", "n", "u", "ready", 0.0, 0, {}, {}, None)
        container = Container("c1", "c", "s1", "p", "n", "u", "img", "ref", "running", 0.0, 0, {}, {})
        with self.assertRaises(TypeError):
            node.cri.stop(sandbox)
        with self.assertRaises(TypeError):
            node.cri.stop_sandbox(container)
        self.assertIsNone(_epoch("", "test"))
        with self.assertRaises(InvalidValue):
            node.cri.pull("")
        for fn, payload in (
            (lambda: parse_sandboxes('{"items": []}', 0.0, raw="yes"), None),  # ty: ignore[invalid-argument-type]
            (lambda: parse_containers('{"containers": []}', 0.0, raw="yes"), None),  # ty: ignore[invalid-argument-type]
            (lambda: parse_images('{"images": []}', raw="yes"), None),  # ty: ignore[invalid-argument-type]
            (lambda: parse_stats('{"stats": []}', raw="yes"), None),  # ty: ignore[invalid-argument-type]
        ):
            del payload
            with self.assertRaises(TypeError):
                fn()


class ClientsConsistencyTest(unittest.TestCase):
    def test_concourse_log_lines_close_and_trailing_line_and_team(self) -> None:
        with self.assertRaises(InvalidValue):
            Concourse("http://ci", "u", "p", team="")
        resp = httpx.Response(
            200, stream=httpx.ByteStream(b'event: event\ndata: {"event":"log","data":{"payload":"1234567890"}}\n\n')
        )
        lines = LogLines(resp, 5, max_bytes=5)
        lines.close()
        self.assertTrue(resp.is_closed)

        resp2 = httpx.Response(
            200, stream=httpx.ByteStream(b'event: event\ndata: {"event":"log","data":{"payload":"1234567890"}}\n\n')
        )
        lines2 = LogLines(resp2, 5, max_bytes=5)
        self.assertEqual(list(lines2), ["1234567890"])
        self.assertTrue(lines2.truncated)

    def test_deb_path_apt_history_and_version(self) -> None:
        self.assertEqual(_path("./.bashrc"), "/.bashrc")
        self.assertEqual(_path("/.env"), "/.env")
        with self.assertRaises(JSONError):
            parse_apt_history("Start-Date: 2026-01-01 00:00:00\nInstall: foo (automatic)\n")
        for bad in ("²:1.0", ":1.0"):
            with self.assertRaises(InvalidValue):
                Version(bad)
        with self.assertRaises(TypeError):
            _ = Version("1.0") < 2

    def test_registry_symlink_to_root(self) -> None:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as t:
            sym = tarfile.TarInfo("a/b")
            sym.type, sym.linkname = tarfile.SYMTYPE, "/"
            t.addfile(sym)
        buf.seek(0)
        _, target, _ = _scan(tarfile.open(fileobj=buf, mode="r|*"), "a/b/etc/hosts")
        self.assertEqual(target, "etc/hosts")

    def test_inventory_ssh_options_and_well_formed_and_ansible_osb_nul(self) -> None:
        self.assertEqual(
            ssh_options('-o "ProxyCommand=ssh -W %h:%p bastion" -oUser=root'),
            ["ProxyCommand=ssh -W %h:%p bastion", "User=root"],
        )
        self.assertFalse(_well_formed({"_meta": {"hostvars": {}}, "g": {"children": [{}]}}))
        with self.assertRaises(InvalidValue):
            Ansible("/tmp/hosts.yaml").play("")
        with self.assertRaises(InvalidValue):
            Ansible("/tmp/hosts.yaml").play("p.yml", limit="a\x00b")
        with self.assertRaises(InvalidValue):
            Osb("http://osb", cold_boot_script="./bad\x00.sh")


class ApiSurfaceConsistencyTest(unittest.TestCase):
    def test_every_dataclass_in_package_is_frozen(self) -> None:
        src = pathlib.Path(ktest_api.__file__).parent
        unfrozen: list[str] = []
        for path in sorted(src.glob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in tree.body:
                if isinstance(node, ast.ClassDef):
                    for dec in node.decorator_list:
                        text = ast.unparse(dec)
                        if "dataclass" in text and "frozen=True" not in text:
                            unfrozen.append(f"{path.name}:{node.name}")
        self.assertEqual(unfrozen, [])

    def test_parameter_order_across_wait_sudo_raw_and_logs(self) -> None:
        for method_name in ("node_ready", "pods_settled", "pods_ready", "new_boot", "until"):
            params = list(inspect.signature(getattr(ktest_api.Wait, method_name)).parameters)
            indices = [params.index(k) for k in ("timeout", "interval", "check", "stopping")]
            self.assertEqual(indices, sorted(indices), f"Wait.{method_name}: {params}")
        for method in (ktest_api.Kubernetes.logs, ktest_api.Kubernetes.log_lines):
            params = list(inspect.signature(method).parameters)
            indices = [params.index(k) for k in ("previous", "tail", "max_bytes")]
            self.assertEqual(indices, sorted(indices), f"{method.__name__}: {params}")
        src = pathlib.Path(ktest_api.__file__).parent
        for path in sorted(src.glob("*.py")):
            if path.name.startswith("_"):
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.FunctionDef) and not node.name.startswith("_"):
                    args = [a.arg for a in node.args.args + node.args.kwonlyargs]
                    if "raw" in args and "sudo" in args:
                        self.assertLess(args.index("sudo"), args.index("raw"), f"{path.name}:{node.name}")

    def test_wait_methods_honor_interval_check_and_stopping(self) -> None:
        fake = Fake()
        fake.answers["k8s_get"] = lambda **_: {"kind": "Node", "metadata": {"name": "w1"}}
        fake.answers["k8s_list"] = lambda **_: [
            {"metadata": {"name": "p1", "namespace": "n"}, "status": {"phase": "Pending"}}
        ]
        p = fake_platform(fake)
        stop = threading.Event()
        stop.set()
        self.assertFalse(p.wait.node_ready("w1", timeout="10m", interval=0.01, stopping=stop).ok)
        self.assertFalse(p.wait.pods_settled("w1", timeout="10m", interval=0.01, stopping=stop).ok)
        self.assertFalse(p.wait.pods_ready("n", timeout="10m", interval=0.01, stopping=stop).ok)
        self.assertFalse(p.wait.new_boot("w1", "b0", timeout="10m", interval=0.01, stopping=stop))
        self.assertFalse(p.wait.new_boot("w1", "b0", timeout=0, interval=0.01, check=False))

    def test_top_level_exports_include_node_subsystem_types(self) -> None:
        for name in (
            "Arrival",
            "Probe",
            "Target",
            "AptChange",
            "AptEvent",
            "InstalledPackage",
            "Version",
            "Cri",
            "RuntimeVersion",
            "Sandbox",
            "Container",
            "Inspect",
            "ContainerStatus",
            "ContainerStats",
        ):
            self.assertTrue(hasattr(ktest_api, name), name)
            self.assertIn(name, ktest_api.__all__)


def _raise(exc: Exception) -> Any:
    raise exc


if __name__ == "__main__":
    unittest.main()
