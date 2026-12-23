"""Tests for NetNS: interface() finds one interface by its name in the output of ip -j -d addr, and a
probe reads its capture."""

import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import override
from unittest import mock

from ktest_api import CommandFailed, Error, JSONError, NotFound, Result, Unreachable
from ktest_api._net_probe import _watch_arrivals
from ktest_api.cri import Inspect, Sandbox
from ktest_api.net import (
    TCPDUMP_EACH,
    Arrival,
    NetNS,
    Probe,
    ProbeResult,
    Target,
    parse_filter,
    parse_qdisc,
)

IP_ADDR = [
    {
        "ifname": "lo",
        "mtu": 65536,
        "flags": ["LOOPBACK", "UP"],
        "addr_info": [{"family": "inet", "local": "127.0.0.1"}],
    },
    {"ifname": "eth0", "mtu": 1450, "flags": ["UP"], "addr_info": [{"family": "inet", "local": "10.244.1.5"}]},
]


class _Cri:
    """The container runtime of a fake node: one sandbox, or none."""

    def __init__(self, sandbox: Sandbox | None, pid: int | None = 4242) -> None:
        self._sandbox = sandbox
        self._pid = pid

    def sandbox(self, _pod: object) -> Sandbox | None:
        return self._sandbox

    def inspect(self, _item: object, raw: bool = False) -> Inspect:
        return Inspect("sb", "ready", self._pid, raw={} if raw else None)


class _Node:
    """A node for a NetNS: its run() records the command and gives one fixed result."""

    def __init__(self, name: str, result: Result, cri: _Cri | None = None) -> None:
        self.name = name
        self.result = result
        self.cri = cri
        self.calls: list[tuple[object, bool]] = []

    def run(self, cmd: object, sudo: bool = False, check: bool = True, **__: object) -> Result:
        self.calls.append((cmd, sudo))
        if check and not self.result.ok:
            raise CommandFailed(self.name, str(cmd), self.result)
        return self.result


class _FailingNode(_Node):
    """A node whose run() raises one exception."""

    def __init__(self, name: str, error: Exception) -> None:
        super().__init__(name, Result(0, "", "", 0.0))
        self.error = error

    @override
    def run(self, cmd: object, sudo: bool = False, check: bool = True, **__: object) -> Result:
        raise self.error


def _netns(name: str, result: Result) -> NetNS:
    return NetNS(_Node(name, result))  # ty: ignore[invalid-argument-type]  # a fake node


def _pod() -> NetNS:
    return _netns("w1", Result(0, json.dumps(IP_ADDR), "", 0.0))


def _sandbox(state: str = "ready") -> Sandbox:
    return Sandbox("sb1", "a", "demo", "uid-1", state, 0.0, 0, {}, {}, None, {})


def _pod_netns(node: _Node) -> NetNS:
    pod = SimpleNamespace(label="demo/a")
    return NetNS(node, pod)  # ty: ignore[invalid-argument-type]  # a fake node and pod


class TestRun(unittest.TestCase):
    def test_host_runs_the_exact_command(self) -> None:
        node = _Node("w1", Result(0, "", "", 0.0))
        NetNS(node).run(["ip", "route"])  # ty: ignore[invalid-argument-type]
        self.assertEqual(node.calls, [(["ip", "route"], False)])

    def test_pod_enters_the_sandbox_namespace(self) -> None:
        node = _Node("w1", Result(0, "", "", 0.0), _Cri(_sandbox()))
        _pod_netns(node).run(["ip", "route"])
        self.assertEqual(node.calls, [(["nsenter", "--net=/proc/4242/ns/net", "--", "ip", "route"], True)])

    def test_pod_without_a_ready_sandbox(self) -> None:
        for cri in (_Cri(None), _Cri(_sandbox("notready"))):
            with self.assertRaisesRegex(Error, "demo/a: no ready sandbox on w1"):
                _pod_netns(_Node("w1", Result(0, "", "", 0.0), cri)).run(["true"])

    def test_pod_without_a_pid(self) -> None:
        with self.assertRaisesRegex(Error, "no pid for sandbox sb1"):
            _pod_netns(_Node("w1", Result(0, "", "", 0.0), _Cri(_sandbox(), pid=None))).run(["true"])

    def test_a_failed_command_raises(self) -> None:
        node = _Node("w1", Result(1, "", "boom", 0.0), _Cri(_sandbox()))
        with self.assertRaises(CommandFailed):
            _pod_netns(node).run(["false"])
        self.assertFalse(_pod_netns(node).run(["false"], check=False).ok)


class TestInterface(unittest.TestCase):
    def test_the_named_interface(self) -> None:
        eth0 = _pod().interface("eth0")
        assert eth0 is not None
        self.assertEqual((eth0.name, eth0.mtu, eth0.up, eth0.addresses), ("eth0", 1450, True, ["10.244.1.5"]))

    def test_none_when_the_interface_does_not_exist(self) -> None:
        self.assertIsNone(_pod().interface("flannel.1"))


def capture(result: Result) -> ProbeResult:
    probe = Probe(_pod(), Target(_netns("w2", result), "10.244.2.7"))
    arrivals: list[Arrival] = []
    errors: list[str] = []
    _watch_arrivals(probe, arrivals, errors)
    return ProbeResult(probe, arrivals=arrivals, errors=errors)


class TestArrivals(unittest.TestCase):
    def test_each_line_has_its_interface(self) -> None:
        out = (
            "eth0 tcpdump: verbose output suppressed, use -v[v]... for full protocol decode\n"
            "eth0 listening on eth0, link-type EN10MB (Ethernet), snapshot length 262144 bytes\n"
            "eth0 16:50:01.123456 IP 10.244.1.5 > 10.244.2.7: ICMP echo request, id 1, seq 1, length 64\n"
            "eth0 1 packet captured\n"
            "lo 0 packets captured\n"
        )
        probe = capture(Result(0, out, "", 1.0))
        self.assertEqual([(a.interface, a.source_address) for a in probe.arrivals], [("eth0", "10.244.1.5")])
        self.assertEqual(probe.errors, [])
        self.assertTrue(probe.expect_path(arrives_on="eth0").ok)

    def test_the_path_check_tells_why_it_saw_nothing(self) -> None:
        for result, why in (
            (Result(0, "tcpdump is not installed\n", "", 0.1), "tcpdump on w2: tcpdump is not installed"),
            (Result(1, "", "nsenter: cannot open /proc/0/ns/net\n", 0.1), "nsenter: cannot open"),
        ):
            check = capture(result).expect_path(arrives_on="eth0")
            self.assertFalse(check.ok)
            self.assertIn(why, json.dumps(check.evidence))


class ProbeThreadTest(unittest.TestCase):
    def test_an_exception_of_the_tcpdump_thread_comes_to_the_caller(self) -> None:
        for error, expected in ((Unreachable("w2: ssh: no route"), Unreachable), (RuntimeError("bug"), Error)):
            target = NetNS(_FailingNode("w2", error))  # ty: ignore[invalid-argument-type]  # a fake node
            source = _netns("w1", Result(1, "", "", 0.0))  # ip route get and ping fail: result.errors
            probe = Probe(source, Target(target, "10.244.2.7"))
            with self.assertRaises(expected) as caught:
                probe.run()
            if expected is Unreachable:
                self.assertIs(caught.exception, error)
            else:
                self.assertIs(caught.exception.__cause__, error)


if __name__ == "__main__":
    unittest.main()


class FailureTest(unittest.TestCase):
    def test_a_failed_ip_or_tc_raises(self) -> None:
        netns = _netns("w1", Result(1, "", "Cannot find device", 0.0))
        with self.assertRaises(CommandFailed):
            netns.interfaces()
        self.assertIsNone(netns.tc("nosuch"))  # no such device: the question gives None
        with self.assertRaisesRegex(CommandFailed, "Operation not permitted"):
            _netns("w1", Result(1, "", "Operation not permitted", 0.0)).tc("eth0")

    def test_no_ipv4_address_is_none_for_the_question_and_not_found_for_a_probe(self) -> None:
        netns = _netns("w1", Result(0, json.dumps([{"ifname": "lo", "mtu": 65536, "addr_info": []}]), "", 0.0))
        self.assertIsNone(netns.address_of())
        probe = netns.probe(netns.at("lo"))  # nothing runs yet
        with self.assertRaisesRegex(NotFound, "no IPv4 address on lo"):
            probe.run()

    def test_output_that_is_not_json_is_an_error(self) -> None:
        with self.assertRaises(Error):
            _netns("w1", Result(0, "not json", "", 0.0)).interfaces()


# A tcpdump that writes one line and its arguments.
FAKE_TCPDUMP = "#!/bin/sh\necho 'IP 10.0.0.1 > 10.0.0.2: ICMP echo request'\necho \"args: $*\"\n"
# Makes the interfaces in the new network namespace, then runs TCPDUMP_EACH ("$0" is the script).
EACH_IN_NETNS = (
    'ip link add "a@b*\\\\x" type dummy && ip link set "a@b*\\\\x" up && ip link add down0 type dummy && '
    'sh -c "$0" sh 5 1 icmp'
)


class TcpdumpEachTest(unittest.TestCase):
    def test_each_interface_that_is_up_gets_its_exact_name(self) -> None:
        if shutil.which("unshare") is None or shutil.which("ip") is None:
            self.skipTest("unshare or ip is not installed")
        if subprocess.run(["unshare", "-rn", "true"], capture_output=True, check=False).returncode != 0:
            self.skipTest("no user namespaces")
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "tcpdump").write_text(FAKE_TCPDUMP, encoding="utf-8")
            Path(tmp, "tcpdump").chmod(0o755)
            env = {**os.environ, "PATH": f"{tmp}:{os.environ.get('PATH', '')}"}
            argv = ["unshare", "-rn", "sh", "-c", EACH_IN_NETNS, TCPDUMP_EACH]
            done = subprocess.run(argv, capture_output=True, text=True, env=env, check=False, timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(
            sorted(done.stdout.splitlines()),
            ["a@b*\\x IP 10.0.0.1 > 10.0.0.2: ICMP echo request", "a@b*\\x args: -i a@b*\\x -nn -l -q -s 96 -c 1 icmp"],
        )


class _TableNode(_Node):
    """A node whose run() gives the result of the first key that is in the command."""

    def __init__(self, name: str, table: dict[str, Result]) -> None:
        super().__init__(name, Result(0, "", "", 0.0))
        self.table = table

    @override
    def run(self, cmd: object, sudo: bool = False, check: bool = True, **__: object) -> Result:
        text = " ".join(cmd) if isinstance(cmd, list) else str(cmd)
        return next((r for key, r in self.table.items() if key in text), self.result)


PING_SUMMARY = "3 packets transmitted, 3 received, 0% packet loss\nrtt min/avg/max/mdev = 0.1/0.2/0.3/0.1 ms\n"


class PingTest(unittest.TestCase):
    """The error model of a probe (R3): a missing tool raises CommandFailed, a failed command goes into
    result.errors, and output of a wrong form raises JSONError."""

    def probe(self, table: dict[str, Result]) -> Probe:
        return Probe(NetNS(_TableNode("w1", table)), Target(None, "10.0.0.2"))  # ty: ignore[invalid-argument-type]

    def test_the_counts_of_ping(self) -> None:
        result = self.probe({"ping": Result(0, PING_SUMMARY, "", 0.0)}).run()
        self.assertEqual((result.sent, result.received, result.rtt_avg, result.rtt_max), (3, 3, 0.2, 0.3))

    def test_a_missing_ping_or_ip_raises(self) -> None:
        # The old probe gave sent 0 and no error for ping 127, and put ip 127 into result.errors.
        missing = Result(127, "", "sudo: ping: command not found\n", 0.0)
        with self.assertRaisesRegex(CommandFailed, "exited 127"):
            self.probe({"ping": missing}).run()
        with self.assertRaisesRegex(CommandFailed, "exited 127"):
            self.probe({"ip -j route get": missing, "ping": Result(0, PING_SUMMARY, "", 0.0)}).run()

    def test_a_failed_ping_with_no_summary_goes_into_the_errors(self) -> None:
        # The old probe gave sent 0 and no error: the cause was lost.
        password = Result(1, "", "sudo: a password is required\n", 0.0)
        result = self.probe({"ping": password}).run()
        self.assertEqual(result.sent, 0)
        self.assertIn("ping on w1: sudo: a password is required", result.errors)

    def test_a_ping_that_works_and_gives_no_summary_is_a_wrong_form(self) -> None:
        with self.assertRaises(JSONError):
            self.probe({"ping": Result(0, "garbage\n", "", 0.0)}).run()

    def test_probe_waits_for_slow_watcher_thread_and_collects_arrivals(self) -> None:
        gate = threading.Event()

        class _SlowTargetNode(_TableNode):
            @override
            def run(self, cmd: object, sudo: bool = False, check: bool = True, **__: object) -> Result:
                text = " ".join(cmd) if isinstance(cmd, list) else str(cmd)
                if "tcpdump" in text:
                    gate.wait(2.0)
                    return Result(0, "eth0 16:50:01.000000 IP 10.0.0.1 > 10.0.0.2: ICMP echo request\n", "", 0.15)
                return super().run(cmd, sudo=sudo, check=check)

        src = NetNS(_TableNode("w1", {"ping": Result(0, PING_SUMMARY, "", 0.0)}))  # ty: ignore[invalid-argument-type]
        dst = NetNS(_SlowTargetNode("w2", {}))  # ty: ignore[invalid-argument-type]
        join_timeouts: list[float | None] = []
        real_join = threading.Thread.join

        def short_join(self_thread: threading.Thread, timeout: float | None = None) -> None:
            join_timeouts.append(timeout)
            if len(join_timeouts) >= 2:
                gate.set()
            real_join(self_thread, 0.02)

        with (
            mock.patch("ktest_api._net_probe.time.sleep"),
            mock.patch.object(threading.Thread, "join", short_join),
        ):
            try:
                result = Probe(src, Target(dst, "10.0.0.2")).count(100).run()
            finally:
                gate.set()
        self.assertGreater(len(join_timeouts), 1)
        self.assertTrue(all(t is not None and t <= 0.1 for t in join_timeouts), join_timeouts)
        self.assertEqual(len(result.arrivals), 1)
        self.assertEqual((result.arrivals[0].interface, result.arrivals[0].source_address), ("eth0", "10.0.0.1"))

    def test_probe_joins_watcher_when_ping_fails(self) -> None:
        watcher_started = threading.Event()
        watcher_done = threading.Event()
        real_sleep = time.sleep

        class _SlowTargetNode(_TableNode):
            @override
            def run(self, cmd: object, sudo: bool = False, check: bool = True, **__: object) -> Result:
                text = " ".join(cmd) if isinstance(cmd, list) else str(cmd)
                if "tcpdump" in text:
                    watcher_started.set()
                    real_sleep(0.1)
                    watcher_done.set()
                    return Result(0, "", "", 0.1)
                return super().run(cmd, sudo=sudo, check=check)

        missing_ping = Result(127, "", "sudo: ping: command not found\n", 0.0)
        src = NetNS(_TableNode("w1", {"ping": missing_ping}))  # ty: ignore[invalid-argument-type]
        dst = NetNS(_SlowTargetNode("w2", {}))  # ty: ignore[invalid-argument-type]
        with (
            mock.patch("ktest_api._net_probe.time.sleep", lambda _: watcher_started.wait(2.0)),
            self.assertRaisesRegex(CommandFailed, "exited 127"),
        ):
            Probe(src, Target(dst, "10.0.0.2")).run()
        self.assertTrue(watcher_done.is_set())


class OutputFormTest(unittest.TestCase):
    """2g: one policy for the fields of ip, bridge and tc. A field that the tool always shows is required, and a
    count of a wrong type is a wrong form: JSONError, never 0 or ""."""

    def test_a_count_of_tc_of_a_wrong_type(self) -> None:
        with self.assertRaises(JSONError):
            parse_qdisc({"kind": "clsact", "bytes": "many"})
        with self.assertRaises(JSONError):
            parse_filter({"kind": "flower", "pref": [1], "options": {}}, "ingress")
        self.assertEqual(parse_qdisc({"kind": "clsact"}).bytes, 0)  # an older tc shows no count

    def test_a_field_that_ip_always_shows(self) -> None:
        netns = _netns("w1", Result(0, json.dumps([{"ifname": "eth0", "addr_info": []}]), "", 0.0))
        with self.assertRaisesRegex(JSONError, "no mtu"):
            netns.interfaces()
        for method, out in (("routes", [{"dev": "eth0"}]), ("neighbors", [{"dev": "eth0"}])):
            with self.subTest(method=method), self.assertRaisesRegex(JSONError, "no dst"):
                getattr(_netns("w1", Result(0, json.dumps(out), "", 0.0)), method)()
