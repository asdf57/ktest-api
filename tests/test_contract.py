"""The contract of each public function and method: a question gives None, [] or False for "not there",
and raises for each other failure; an action raises NotFound for a missing object, unless
ignore_not_found=True; each failure is a ktest_api.Error subclass that the docstring names.

CONTRACT has an entry for each public function and method (test_docs.public_functions). A new method
without an entry fails test_the_table_lists_each_public_method. An entry runs its cases against the
fake clients of _fake.py, and a local HTTP server for the clients of other systems. A case that
cannot run against the fakes is static: the entry tells why."""

import ast
import dataclasses
import hashlib
import http.server
import inspect
import json
import pathlib
import re
import shlex
import threading
import types
import typing
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, override
from unittest import mock

import public_calls
import pytest
from _fake import Fake, FakeSSH, fake_platform
from test_docs import public_functions

import ktest_api
from ktest_api import (
    CommandFailed,
    ConcourseError,
    DebError,
    Error,
    InvalidValue,
    Journal,
    JSONError,
    KubeNotFound,
    Kubernetes,
    Limits,
    Node,
    NotFound,
    OsbError,
    Platform,
    Pod,
    Refused,
    RegistryError,
    Result,
    StatusError,
    Unreachable,
    Wait,
    WaitResult,
    WaitTimeout,
    errors,
)
from ktest_api import _kube as kube
from ktest_api import _ssh as ssh
from ktest_api._inventory import Node as SiteNode
from ktest_api._proc import Completed, Deadline
from ktest_api._ssh import Result as SSHResult
from ktest_api.ansible import Ansible, InventoryEntry
from ktest_api.concourse import Build, Concourse, LogLines
from ktest_api.deb import Package, Repository
from ktest_api.device import Device, Mlx
from ktest_api.kubernetes import Event, Health, K8sNode, KubeletConfig, NodeUsage, ServiceEndpoints, Workload
from ktest_api.net import Interface, NetNS, NftRuleset, TcState
from ktest_api.node import parse_cmdline
from ktest_api.osb import Osb
from ktest_api.registry import Image
from ktest_api.result import Handle

Kind = Literal["question", "action", "other"]


@dataclass(frozen=True)
class Env:
    """What a call needs: the platform with the fake clients, and the URL of the local HTTP server."""

    p: Platform
    url: str


@dataclass(frozen=True)
class Case:
    """One call: the answers of the fake clients, the call, and the result (a value or an exception
    class). RETURNS means: the call returns, and the value is not checked."""

    call: Callable[[Env], Any]
    answers: Mapping[str, Any] = field(default_factory=dict)
    expect: Any = None


@dataclass(frozen=True)
class Entry:
    kind: Kind
    missing: Case | None = None  # the object or the name does not exist
    gone: Case | None = None  # the object that is called does not exist: NotFound, for each kind
    failure: Case | None = None  # the command or the API fails for another reason
    corrupt: Case | None = None  # the output of a command or an API has a wrong form
    bad: Case | None = None  # a value of the caller has a wrong form
    ignored: Case | None = None  # ignore_not_found=True and no object: no exception
    unchecked: Case | None = None  # check=False: the result in place of an exception
    refused: Case | None = None  # Limits(read_only=True): Refused, and nothing goes out
    static: str = ""  # why a case does not run against the fakes


RETURNS = object()
CASES = ("missing", "gone", "failure", "corrupt", "bad", "ignored", "unchecked", "refused")


# --- the fake answers ----------------------------------------------------------------------------


def ok(stdout: str = "") -> Result:
    return Result(0, stdout, "", 0.0)


def fails(stderr: str, rc: int = 1, stdout: str = "") -> Result:
    return Result(rc, stdout, stderr, 0.0)


DENIED = fails("Permission denied")
CRI_NOT_FOUND = fails("rpc error: code = NotFound desc = an error occurred when try to find container")
# The answer of crictl with no items: crictl prints each list, also an empty one.
CRI_EMPTY = json.dumps({"items": [], "containers": [], "images": [], "stats": []})
CLOCK = {"date +%s.%N": ok("1000.0\n"), "cat /proc/uptime": ok("10.0 20.0\n")}
IP_ADDR = json.dumps([{"ifname": "eth0", "mtu": 1500, "flags": ["UP"], "addr_info": []}])
# The PF eth0 with one VF (index 0), as ip -j -d link shows it.
PF_VFS = json.dumps([{"ifname": "eth0", "vfinfo_list": [{"vf": 0, "address": "02:00:00:00:00:01"}]}])
# ip cannot find the interface of a change, and ip refuses a change that exists.
NO_IP_DEVICE_TO_SET = fails('Cannot find device "nosuch"')
FILE_EXISTS = fails("RTNETLINK answers: File exists", 2)
# ethtool -k of an interface with one feature, and ethtool -g or -l that shows only rx.
ETHTOOL_K = "Features for eth0:\ngro: on\n"
ONLY_RX = "Pre-set maximums:\nRX:\t\t8192\nCurrent hardware settings:\nRX:\t\t1024\n"
# eth0 is down: a rename can run.
IP_DOWN = json.dumps([{"ifname": "eth0", "mtu": 1500, "flags": [], "addr_info": []}])
NO_IPV4 = json.dumps([{"ifname": "lo", "mtu": 65536, "addr_info": []}])
HEAD = ok("b1\n10.0 20.0\ncpu 1 2 3\nbtime 1000\n")
POD = Pod.from_raw({"metadata": {"name": "a", "namespace": "n", "uid": "u"}, "spec": {"nodeName": "w1"}})
LOST_POD = Pod.from_raw({"metadata": {"name": "a", "namespace": "n", "uid": "u"}, "spec": {"nodeName": "gone"}})
PENDING = {"metadata": {"name": "a", "namespace": "n"}, "status": {"phase": "Pending"}}
NODES = [SiteNode("w1", "10.0.0.3", in_cluster=True)]
# A sysfs path that is not there: the device or the interface is gone.
NO_PATH = {
    "stat -L": fails("stat: cannot statx: No such file or directory"),
    "find": fails("find: the path: No such file or directory"),
}


class Exec:
    """The answer of the fake SSH client: the Result of the first key that is a part of the command.
    Another command gives exit code 0 and no output."""

    def __init__(self, table: Mapping[str, Result | Exception]) -> None:
        self.table = table

    def __call__(self, cmd: str | list[str], **_: object) -> Result:
        text = shlex.join(cmd) if isinstance(cmd, list) else cmd
        for key, value in self.table.items():
            if key in text:
                if isinstance(value, Exception):
                    raise value
                return value
        return ok()


def run(table: Mapping[str, Result | Exception]) -> dict[str, Any]:
    """The answers for node commands."""
    return {"exec": Exec(table)}


def throw(e: Exception) -> None:
    raise e


def raising(e: Exception) -> Callable[..., None]:
    return lambda **_: throw(e)


def refused(code: int = 403) -> Callable[..., None]:
    """A refusal of the Kubernetes API."""
    return raising(StatusError(code, "Forbidden", "the API refuses"))


def w1(env: Env) -> Node:
    node = env.p.node("w1")
    assert node is not None
    return node


def eth(env: Env) -> Any:
    found = w1(env).netns.interface("eth0")
    assert found is not None
    return found


def eth_with(result: Result) -> dict[str, Any]:
    return run({"ip -j -d addr": ok(IP_ADDR), "ethtool": result})


def eth0(env: Env) -> Interface:
    """The interface eth0 of w1, with no question: a refused or a bad call sends nothing."""
    return Interface("eth0", "", None, 1500, True, [], "", None, w1(env).netns)


def eth_change(table: dict[str, Result]) -> dict[str, Any]:
    """The answers for an action on eth0: ip -j -d addr finds eth0, and the table answers ethtool."""
    return run({"ip -j -d addr": ok(IP_ADDR), **table})


def stats_with(result: Result) -> dict[str, Any]:
    return run({"ip -j -d addr": ok(IP_ADDR), "ip -j -s": result})


def device(env: Env, role: Literal["pf", "vf", "device"], bus: str = "pci") -> Device:
    return Device(node=w1(env), address="0000:3b:00.0", bus=bus, driver="mlx5_core", role=role, numa_node=None)


def timeline_parts(timeline: Any) -> tuple[Any, Any, Any]:
    return timeline.units, timeline.files, timeline.processes


def pod_netns(env: Env) -> NetNS:
    return NetNS(w1(env), POD)


def pid_netns(env: Env) -> NetNS:
    return w1(env).netns_of(1234)


def tc_state(env: Env) -> TcState:
    return TcState(w1(env).netns, "eth0", [], {"ingress": [], "egress": []})


NO_SANDBOX = run({"crictl pods": ok('{"items": []}'), **CLOCK})
# The process 1234 of node.netns_of(1234) does not exist.
NO_PROCESS = run({"/proc/1234/ns/net": fails("nsenter: cannot open /proc/1234/ns/net: No such file or directory")})


def inventory(entries: dict[str, InventoryEntry] | Callable[..., Any]) -> dict[str, Any]:
    return {"inventory": entries, "group_vars": {} if not callable(entries) else entries}


# --- the local HTTP server for the clients of other systems ------------------------------------------

PACKAGES = "Package: cni\nVersion: 1.0-1\nArchitecture: amd64\nFilename: cni.deb\n"
RELEASE = f"SHA256:\n {hashlib.sha256(PACKAGES.encode()).hexdigest()} {len(PACKAGES)} Packages\n"


class Answers(http.server.BaseHTTPRequestHandler):
    """The answers by path: a Concourse token, 404 under /missing, 403 under /denied, text that is not
    JSON under /corrupt, an OSB entry under /found/nodes/, and a Release file and a Packages index under
    /repo."""

    def do_GET(self) -> None:
        self.answer()

    def do_POST(self) -> None:
        self.answer()

    def answer(self) -> None:
        path = self.path.removeprefix("/v2")
        if path.endswith("/sky/issuer/token"):
            self.send(200, json.dumps({"access_token": "t"}))
        elif path == "/repo/Packages":
            self.send(200, PACKAGES)
        elif path == "/repo/Release":
            self.send(200, RELEASE)
        elif path.startswith("/found/api/v1/teams/"):
            self.send(200, json.dumps([{"id": 1, "name": "1", "status": "succeeded"}]))
        elif path.startswith("/found/nodes/"):
            self.send(200, json.dumps({"lom": "10.0.40.12", "path": path}))
        elif path.startswith("/denied"):
            self.send(403, "denied")
        elif path.startswith("/corrupt"):
            self.send(200, "not json")
        else:
            self.send(404, "{}")

    def send(self, code: int, body: str) -> None:
        data = body.encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    @override
    def log_message(self, format: str, *args: Any) -> None:
        pass


@pytest.fixture(scope="module", name="url")
def fixture_url() -> Iterator[str]:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Answers)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def osb(env: Env, prefix: str) -> Osb:
    return Osb(f"http://{env.url}/{prefix}")


def ci(env: Env, prefix: str) -> Concourse:
    return Concourse(f"http://{env.url}/{prefix}", username="u", password="p", timeout=5)


def image(env: Env, prefix: str) -> Image:
    return Image(f"{env.url}/{prefix}/tool:v1", timeout=5)


# --- the table -------------------------------------------------------------------------------------

K8S_GONE = {"k8s_get": None}
K8S_REFUSES_PATCH = {"k8s_get": {"metadata": {}}, "k8s_patch": refused(422)}
OTHER = Entry("other")

CONTRACT: dict[str, Entry] = {
    "seconds": Entry("other", bad=Case(lambda e: ktest_api.seconds("5x"), expect=InvalidValue)),
    # Ansible
    "Ansible.play": Entry(
        "action",
        missing=Case(lambda e: Ansible("/nonexistent/hosts.yaml").play("nosuch.yml"), expect=NotFound),
        refused=Case(lambda e: e.p.ansible.play("nosuch.yml"), expect=Refused),
        static="a failed play needs ansible-playbook and a play: tests/test_inventory.py",
    ),
    "Ansible.inventory": Entry("question", static="runs ansible-inventory on a file: tests/test_inventory.py"),
    "Ansible.group_vars": Entry("question", static="runs ansible-inventory on a file: tests/test_inventory.py"),
    # Data classes and builders: they read data in memory and run nothing.
    "BootTimeline.since": OTHER,
    "Event.from_raw": Entry("other", corrupt=Case(lambda e: Event.from_raw({"count": "many"}), expect=JSONError)),
    "Journal.first": OTHER,
    "KernelCmdline.get": Entry("question", missing=Case(lambda e: parse_cmdline("ro").get("x"), expect=None)),
    "KernelCmdline.has": Entry("question", missing=Case(lambda e: parse_cmdline("ro").has("x"), expect=False)),
    "K8sNode.from_raw": Entry(
        "other", corrupt=Case(lambda e: K8sNode.from_raw({"spec": {"taints": "x"}}), expect=JSONError)
    ),
    "K8sNode.to_json": OTHER,
    "ServiceEndpoints.from_raw": Entry(
        "other",
        corrupt=Case(lambda e: ServiceEndpoints.from_raw({}, [{"endpoints": [{"addresses": "x"}]}]), expect=JSONError),
    ),
    "NodeUsage.from_raw": Entry(
        "other",
        corrupt=Case(lambda e: NodeUsage.from_raw({"node": {"cpu": {"usageNanoCores": "x"}}}), expect=JSONError),
    ),
    "Pod.from_raw": Entry("other", corrupt=Case(lambda e: Pod.from_raw({"status": {"podIPs": [1]}}), expect=JSONError)),
    "Pod.label": OTHER,
    "Pod.running": OTHER,
    "Workload.rolled_out": OTHER,
    "Workload.from_raw": Entry(
        "other", corrupt=Case(lambda e: Workload.from_raw({"spec": {"replicas": "x"}}), expect=JSONError)
    ),
    "Reference.parse": OTHER,
    "Result.ok": OTHER,
    "Result.lines": OTHER,
    "Result.json": Entry("other", corrupt=Case(lambda e: Result(0, "not json", "", 0.0).json(), expect=JSONError)),
    "Result.json_list": Entry("other", corrupt=Case(lambda e: Result(0, "{}", "", 0.0).json_list(), expect=JSONError)),
    "Probe.via": Entry("other", bad=Case(lambda e: w1(e).netns.probe("10.0.0.2").via("a/b"), expect=InvalidValue)),
    "Probe.count": OTHER,
    "Probe.describe": OTHER,
    "NetNS.at": Entry("other", bad=Case(lambda e: w1(e).netns.at("a/b"), expect=InvalidValue)),
    "NetNS.probe": OTHER,
    "NodeGroup.run": OTHER,
    "Nodes.run": OTHER,
    "Nodes.close": OTHER,
    "LogLines.close": OTHER,
    "Platform.close": OTHER,
    "ProbeResult.expect_reachable": OTHER,
    "ProbeResult.expect_unreachable": OTHER,
    "ProbeResult.expect_loss": OTHER,
    "ProbeResult.expect_latency": OTHER,
    "ProbeResult.expect_path": OTHER,
    "ProbeResult.expect_mtu": OTHER,
    "TcState.find": Entry("other", bad=Case(lambda e: tc_state(e).find("up"), expect=InvalidValue)),
    "TcState.packets": Entry("other", bad=Case(lambda e: tc_state(e).packets("up"), expect=InvalidValue)),
    "TcState.expect_qdisc": OTHER,
    "TcState.expect_filter": Entry(
        "other", bad=Case(lambda e: tc_state(e).expect_filter("up", "flower"), expect=InvalidValue)
    ),
    "Items.truncated": OTHER,
    "Handle.undo": Entry(
        "action",
        failure=Case(lambda e: Handle(lambda: throw(CommandFailed("w1", "mv", DENIED))).undo(), expect=CommandFailed),
        static="an undo restores the state that the handle holds: no object to miss",
    ),
    # Device
    "Device.interfaces": Entry(
        "question",
        missing=Case(lambda e: device(e, "pf").interfaces(), run({"ls -1": fails("No such file or directory", 2)}), []),
        gone=Case(
            lambda e: device(e, "pf").interfaces(), run({"ls -1": fails("No such file", 2), **NO_PATH}), NotFound
        ),
        failure=Case(lambda e: device(e, "pf").interfaces(), run({"ls -1": DENIED}), CommandFailed),
    ),
    "Device.pf": Entry(
        "question",
        missing=Case(lambda e: device(e, "pf").pf(), expect=None),
        gone=Case(lambda e: device(e, "vf").pf(), run(NO_PATH), NotFound),
        failure=Case(lambda e: device(e, "vf").pf(), run({"find": DENIED}), CommandFailed),
    ),
    "Device.vf_count": Entry(
        "question",
        missing=Case(lambda e: device(e, "vf").vf_count(), expect=None),
        gone=Case(
            lambda e: device(e, "pf").vf_count(), run({"sriov_numvfs": fails("No such file"), **NO_PATH}), NotFound
        ),
        failure=Case(lambda e: device(e, "pf").vf_count(), run({"sriov_numvfs": DENIED}), CommandFailed),
        corrupt=Case(lambda e: device(e, "pf").vf_count(), run({"sriov_numvfs": ok("x\n")}), JSONError),
    ),
    "Device.vfs": Entry(
        "question",
        missing=Case(lambda e: device(e, "vf").vfs(), expect=None),
        failure=Case(lambda e: device(e, "pf").vfs(), run({"ls -1": DENIED}), CommandFailed),
    ),
    "Device.devlink_info": Entry(
        "question",
        missing=Case(lambda e: device(e, "device", bus="virtio").devlink_info(), expect=None),
        gone=Case(
            lambda e: device(e, "pf").devlink_info(), run({"devlink": fails("No such device"), **NO_PATH}), NotFound
        ),
        failure=Case(lambda e: device(e, "pf").devlink_info(), run({"devlink": DENIED}), CommandFailed),
        corrupt=Case(lambda e: device(e, "pf").devlink_info(), run({"devlink": ok('{"x": 1}')}), JSONError),
    ),
    "Device.devlink_params": Entry(
        "question",
        missing=Case(lambda e: device(e, "device", bus="virtio").devlink_params(), expect=[]),
        gone=Case(
            lambda e: device(e, "pf").devlink_params(), run({"devlink": fails("No such device"), **NO_PATH}), NotFound
        ),
        failure=Case(lambda e: device(e, "pf").devlink_params(), run({"devlink": DENIED}), CommandFailed),
    ),
    "Device.create_vfs": Entry(
        "action",
        gone=Case(
            lambda e: device(e, "pf").create_vfs(2), run({"sriov_numvfs": fails("No such file"), **NO_PATH}), NotFound
        ),
        failure=Case(
            lambda e: device(e, "pf").create_vfs(2), run({"tee": DENIED, "sriov_numvfs": ok("0\n32\n")}), CommandFailed
        ),
        corrupt=Case(lambda e: device(e, "pf").create_vfs(2), run({"sriov_numvfs": ok("x\n")}), JSONError),
        bad=Case(lambda e: device(e, "pf").create_vfs(0), expect=InvalidValue),
        refused=Case(lambda e: device(e, "pf").create_vfs(2), expect=Refused),
    ),
    "Device.remove_vfs": Entry(
        "action",
        gone=Case(
            lambda e: device(e, "pf").remove_vfs(), run({"sriov_numvfs": fails("No such file"), **NO_PATH}), NotFound
        ),
        failure=Case(
            lambda e: device(e, "pf").remove_vfs(), run({"tee": DENIED, "sriov_numvfs": ok("2\n32\n")}), CommandFailed
        ),
        bad=Case(lambda e: device(e, "vf").remove_vfs(), expect=InvalidValue),
        refused=Case(lambda e: device(e, "pf").remove_vfs(), expect=Refused),
    ),
    "Device.set_vf": Entry(
        "action",
        missing=Case(
            lambda e: device(e, "pf").set_vf(3, trust=True),
            run({"ls -1": ok("eth0\n"), "ip -j -d": ok(PF_VFS)}),
            NotFound,
        ),
        gone=Case(
            lambda e: device(e, "pf").set_vf(0, trust=True),
            run({"ls -1": fails("No such file", 2), **NO_PATH}),
            NotFound,
        ),
        failure=Case(
            lambda e: device(e, "pf").set_vf(0, trust=True),
            run({"ls -1": ok("eth0\n"), "ip -j -d": ok(PF_VFS), "ip link set": DENIED}),
            CommandFailed,
        ),
        corrupt=Case(
            lambda e: device(e, "pf").set_vf(0, trust=True),
            run({"ls -1": ok("eth0\n"), "ip -j -d": ok("not json")}),
            JSONError,
        ),
        bad=Case(lambda e: device(e, "pf").set_vf(0, mac="02:00"), expect=InvalidValue),
        refused=Case(lambda e: device(e, "pf").set_vf(0, trust=True), expect=Refused),
    ),
    "Device.mlx": Entry(
        "question",
        missing=Case(lambda e: device(e, "device", bus="virtio").mlx(), expect=None),
        static="it runs nothing: it gives the Mlx object or None",
    ),
    "Mlx.firmware": Entry(
        "question",
        gone=Case(lambda e: Mlx(w1(e), "0000:3b:00.0").firmware(), run({"mstflint": fails("x"), **NO_PATH}), NotFound),
        failure=Case(lambda e: Mlx(w1(e), "0000:3b:00.0").firmware(), run({"mstflint": DENIED}), CommandFailed),
        corrupt=Case(lambda e: Mlx(w1(e), "0000:3b:00.0").firmware(), run({"mstflint": ok("garbage\n")}), JSONError),
        static="the card is the object that is called: there is nothing to miss",
    ),
    "Mlx.config": Entry(
        "question",
        gone=Case(lambda e: Mlx(w1(e), "0000:3b:00.0").config(), run({"mstconfig": fails("x"), **NO_PATH}), NotFound),
        failure=Case(lambda e: Mlx(w1(e), "0000:3b:00.0").config(), run({"mstconfig": DENIED}), CommandFailed),
        corrupt=Case(lambda e: Mlx(w1(e), "0000:3b:00.0").config(), run({"mstconfig": ok("garbage\n")}), JSONError),
        missing=Case(
            lambda e: Mlx(w1(e), "0000:3b:00.0").config(["NOSUCH"]),
            run({"mstconfig": fails("", 3, "-E- Failed to find Param / TLV with name 'NOSUCH' port 0 module -1\n")}),
            {},
        ),
        bad=Case(lambda e: Mlx(w1(e), "0000:3b:00.0").config(["--yes"]), expect=InvalidValue),
    ),
    # dpkg
    "Dpkg.packages": Entry(
        "question",
        missing=Case(lambda e: w1(e).dpkg.packages("nosuch*"), run({"dpkg-query": fails("no packages found")}), []),
        failure=Case(lambda e: w1(e).dpkg.packages(), run({"dpkg-query": fails("not found", 127)}), CommandFailed),
        corrupt=Case(lambda e: w1(e).dpkg.packages(), run({"dpkg-query": ok("garbage\n")}), JSONError),
        bad=Case(lambda e: w1(e).dpkg.packages("--admindir=/tmp"), expect=InvalidValue),
    ),
    "Dpkg.package": Entry(
        "question",
        missing=Case(lambda e: w1(e).dpkg.package("nosuch"), run({"dpkg-query": fails("no packages found")}), None),
        failure=Case(lambda e: w1(e).dpkg.package("a"), run({"dpkg-query": fails("not found", 127)}), CommandFailed),
    ),
    "Dpkg.package_of": Entry(
        "question",
        missing=Case(lambda e: w1(e).dpkg.package_of("/x"), run({"dpkg-query": fails("no path found")}), None),
        failure=Case(lambda e: w1(e).dpkg.package_of("/x"), run({"dpkg-query": fails("x", 2)}), CommandFailed),
    ),
    "Dpkg.files": Entry(
        "question",
        missing=Case(lambda e: w1(e).dpkg.files("nosuch"), run({"dpkg-query": fails("not installed")}), None),
        failure=Case(lambda e: w1(e).dpkg.files("a"), run({"dpkg-query": fails("x", 2)}), CommandFailed),
    ),
    "Dpkg.history": Entry(
        "question",
        missing=Case(
            lambda e: w1(e).dpkg.history(), run({"find /var/log/apt": fails("find: '/var/log/apt': No such file")}), []
        ),
        failure=Case(lambda e: w1(e).dpkg.history(), run({"find /var/log/apt": DENIED}), CommandFailed),
        bad=Case(lambda e: w1(e).dpkg.history(package="-o"), expect=InvalidValue),
    ),
    # Interface
    "Interface.driver": Entry(
        "question",
        gone=Case(lambda e: eth(e).driver(), eth_with(fails("No such device")), NotFound),
        failure=Case(lambda e: eth(e).driver(), eth_with(DENIED), CommandFailed),
        corrupt=Case(lambda e: eth(e).driver(), eth_with(ok("garbage\n")), JSONError),
    ),
    "Interface.link": Entry(
        "question",
        gone=Case(lambda e: eth(e).link(), eth_with(fails("No such device")), NotFound),
        failure=Case(lambda e: eth(e).link(), eth_with(DENIED), CommandFailed),
        corrupt=Case(lambda e: eth(e).link(), eth_with(ok("garbage\n")), JSONError),
    ),
    "Interface.features": Entry(
        "question",
        missing=Case(lambda e: eth(e).features(), eth_with(fails("Operation not supported")), None),
        gone=Case(lambda e: eth(e).features(), eth_with(fails("No such device")), NotFound),
        failure=Case(lambda e: eth(e).features(), eth_with(DENIED), CommandFailed),
        corrupt=Case(lambda e: eth(e).features(), eth_with(ok("garbage\n")), JSONError),
    ),
    **{
        f"Interface.{q}": Entry(
            "question",
            missing=Case(lambda e, q=q: getattr(eth(e), q)(), eth_with(fails("Operation not supported")), None),
            gone=Case(lambda e, q=q: getattr(eth(e), q)(), eth_with(fails("No such device")), NotFound),
            failure=Case(lambda e, q=q: getattr(eth(e), q)(), eth_with(DENIED), CommandFailed),
            corrupt=Case(lambda e, q=q: getattr(eth(e), q)(), eth_with(ok("garbage\n")), JSONError),
        )
        for q in ("rings", "channels", "coalesce", "pause", "module")
    },
    "Interface.stats": Entry(
        "question",
        gone=Case(lambda e: eth(e).stats(), stats_with(fails('Device "eth0" does not exist.')), NotFound),
        failure=Case(lambda e: eth(e).stats(), stats_with(DENIED), CommandFailed),
        corrupt=Case(lambda e: eth(e).stats(), stats_with(ok("not json")), JSONError),
        static="an interface that exists has the counters of the kernel: .driver is None if the driver has none",
    ),
    "Interface.device": Entry(
        "question",
        missing=Case(
            lambda e: eth(e).device(),
            run({"ip -j -d addr": ok(IP_ADDR), "find": fails("find: '/sys/class/net/eth0/device': No such file")}),
            None,
        ),
        gone=Case(lambda e: eth(e).device(), run({"ip -j -d addr": ok(IP_ADDR), **NO_PATH}), NotFound),
        failure=Case(lambda e: eth(e).device(), run({"ip -j -d addr": ok(IP_ADDR), "find": DENIED}), CommandFailed),
    ),
    "Interface.set_feature": Entry(
        "action",
        missing=Case(
            lambda e: eth(e).set_feature("no-such", True), eth_change({"ethtool -k": ok(ETHTOOL_K)}), NotFound
        ),
        gone=Case(lambda e: eth(e).set_feature("gro", True), eth_with(fails("No such device")), NotFound),
        failure=Case(
            lambda e: eth(e).set_feature("gro", False),
            eth_change({"ethtool -k": ok(ETHTOOL_K), "ethtool -K": DENIED}),
            CommandFailed,
        ),
        corrupt=Case(lambda e: eth(e).set_feature("gro", True), eth_with(ok("garbage\n")), JSONError),
        bad=Case(lambda e: eth0(e).set_feature("Bad Name", True), expect=InvalidValue),
        refused=Case(lambda e: eth0(e).set_feature("gro", True), expect=Refused),
    ),
    **{
        f"Interface.{action}": Entry(
            "action",
            missing=Case(
                lambda e, a=action: getattr(eth(e), a)(tx=1), eth_change({f"ethtool {q}": ok(ONLY_RX)}), NotFound
            ),
            gone=Case(lambda e, a=action: getattr(eth(e), a)(rx=1), eth_with(fails("No such device")), NotFound),
            failure=Case(
                lambda e, a=action: getattr(eth(e), a)(rx=1),
                eth_change({f"ethtool {q}": ok(ONLY_RX), f"ethtool {q.upper()}": DENIED}),
                CommandFailed,
            ),
            corrupt=Case(lambda e, a=action: getattr(eth(e), a)(rx=1), eth_with(ok("garbage\n")), JSONError),
            bad=Case(lambda e, a=action: getattr(eth0(e), a)(), expect=InvalidValue),
            refused=Case(lambda e, a=action: getattr(eth0(e), a)(rx=1), expect=Refused),
        )
        for action, q in (("set_rings", "-g"), ("set_channels", "-l"))
    },
    # The inventory
    "InventoryHost.host": Entry(
        "question",
        missing=Case(lambda e: w1(e).inventory.host, inventory({}), None),
        failure=Case(
            lambda e: w1(e).inventory.host, inventory(raising(ktest_api.AnsibleError("x"))), ktest_api.AnsibleError
        ),
    ),
    "InventoryHost.groups": Entry(
        "question",
        missing=Case(lambda e: w1(e).inventory.groups, inventory({}), []),
        failure=Case(
            lambda e: w1(e).inventory.groups, inventory(raising(ktest_api.AnsibleError("x"))), ktest_api.AnsibleError
        ),
    ),
    "InventoryHost.hostvars": Entry(
        "question",
        missing=Case(lambda e: w1(e).inventory.hostvars, inventory({}), {}),
        failure=Case(
            lambda e: w1(e).inventory.hostvars, inventory(raising(ktest_api.AnsibleError("x"))), ktest_api.AnsibleError
        ),
    ),
    "Nodes.inventory_data": Entry(
        "question",
        missing=Case(lambda e: e.p.nodes.inventory_data(), inventory({}), {}),
        failure=Case(
            lambda e: e.p.nodes.inventory_data(),
            inventory(raising(ktest_api.AnsibleError("x"))),
            ktest_api.AnsibleError,
        ),
    ),
    "Nodes.group_vars": Entry(
        "question",
        missing=Case(lambda e: e.p.nodes.group_vars("nosuch"), inventory({}), None),
        failure=Case(
            lambda e: e.p.nodes.group_vars("a"), inventory(raising(ktest_api.AnsibleError("x"))), ktest_api.AnsibleError
        ),
    ),
    "Nodes.group": Entry(
        "question",
        missing=Case(lambda e: e.p.nodes.group("nosuch"), inventory({}), None),
        failure=Case(
            lambda e: e.p.nodes.group("a"), inventory(raising(ktest_api.AnsibleError("x"))), ktest_api.AnsibleError
        ),
    ),
    "Nodes.get": Entry("question", missing=Case(lambda e: e.p.nodes.get("nosuch"), expect=None)),
    "Nodes.others": Entry(
        "question",
        missing=Case(lambda e: e.p.nodes.others("nosuch"), expect=None),
    ),
    "Platform.node": Entry("question", missing=Case(lambda e: e.p.node("nosuch"), expect=None)),
    "Limits.path_patterns": Entry(
        "question", missing=Case(lambda e: ktest_api.Limits().path_patterns("allowed_certificate_paths"), expect=None)
    ),
    "Limits.path_refusal": Entry(
        "question",
        missing=Case(lambda e: ktest_api.Limits().path_refusal("/etc/hostname", "allowed_file_paths"), expect=None),
    ),
    "Platform.pod_netns": Entry(
        "other",
        gone=Case(lambda e: e.p.pod_netns(LOST_POD), expect=NotFound),
        static="it makes the object of a pod: the pod must be on a node of the inventory",
    ),
    # Kubernetes questions
    "Kubernetes.version": Entry(
        "question",
        failure=Case(lambda e: e.p.k8s.version(), {"k8s_version": refused()}, StatusError),
        static="the version always exists: an answer with no gitVersion is JSONError below the fake "
        "(tests/test_kube.py)",
    ),
    "Kubernetes.get": Entry(
        "question",
        missing=Case(lambda e: e.p.k8s.get("v1", "Pod", "x", "n"), expect=None),
        failure=Case(lambda e: e.p.k8s.get("v1", "Pod", "x", "n"), {"k8s_get": refused()}, StatusError),
        bad=Case(lambda e: e.p.k8s.get("v1", "pods", "x", "n"), expect=InvalidValue),
    ),
    "Kubernetes.logs": Entry(
        "question",
        missing=Case(lambda e: e.p.k8s.logs("n", "x"), {"k8s_logs": None}, None),
        failure=Case(lambda e: e.p.k8s.logs("n", "x"), {"k8s_logs": refused(500)}, StatusError),
        bad=Case(lambda e: e.p.k8s.logs("N S", "x"), expect=InvalidValue),
    ),
    "Kubernetes.log_lines": Entry(
        "question",
        missing=Case(lambda e: e.p.k8s.log_lines("n", "x"), {"k8s_logs": None}, None),
        failure=Case(lambda e: e.p.k8s.log_lines("n", "x"), {"k8s_logs": refused(500)}, StatusError),
        bad=Case(lambda e: e.p.k8s.log_lines("N S", "x"), expect=InvalidValue),
    ),
    "Kubernetes.list": Entry(
        "question",
        missing=Case(lambda e: e.p.k8s.list("v1", "Pod", "n"), expect=[]),
        failure=Case(lambda e: e.p.k8s.list("v1", "Pod", "n"), {"k8s_list": refused()}, StatusError),
        bad=Case(lambda e: e.p.k8s.list("v1", "pods", "n"), expect=InvalidValue),
    ),
    "Kubernetes.pod": Entry(
        "question",
        missing=Case(lambda e: e.p.k8s.pod("n", "nosuch"), expect=None),
        failure=Case(lambda e: e.p.k8s.pod("n", "a"), {"k8s_get": refused()}, StatusError),
        corrupt=Case(lambda e: e.p.k8s.pod("n", "a"), {"k8s_get": {"status": {"containerStatuses": "x"}}}, JSONError),
        bad=Case(lambda e: e.p.k8s.pod("n", "a/b"), expect=InvalidValue),
    ),
    "Kubernetes.pods": Entry(
        "question",
        missing=Case(lambda e: e.p.k8s.pods("n"), expect=[]),
        failure=Case(lambda e: e.p.k8s.pods("n"), {"k8s_list": refused()}, StatusError),
        bad=Case(lambda e: e.p.k8s.pods("n", name="("), expect=InvalidValue),
    ),
    "Kubernetes.running_pods": Entry(
        "question",
        missing=Case(lambda e: e.p.k8s.running_pods("n"), expect=[]),
        failure=Case(lambda e: e.p.k8s.running_pods("n"), {"k8s_list": refused()}, StatusError),
        bad=Case(lambda e: e.p.k8s.running_pods("n", name="("), expect=InvalidValue),
    ),
    "Kubernetes.node": Entry(
        "question",
        missing=Case(lambda e: e.p.k8s.node("nosuch"), expect=None),
        failure=Case(lambda e: e.p.k8s.node("w1"), {"k8s_get": refused()}, StatusError),
    ),
    "Kubernetes.usage": Entry(
        "question",
        missing=Case(lambda e: e.p.k8s.usage("nosuch"), expect=None),
        failure=Case(lambda e: e.p.k8s.usage("w1"), {"k8s_node_proxy": refused(503)}, StatusError),
        corrupt=Case(lambda e: e.p.k8s.usage("w1"), {"k8s_node_proxy": {"pods": "x"}}, JSONError),
        bad=Case(lambda e: e.p.k8s.usage("a/b"), expect=InvalidValue),
    ),
    "Kubernetes.service_endpoints": Entry(
        "question",
        missing=Case(lambda e: e.p.k8s.service_endpoints("n", "x"), expect=None),
        failure=Case(lambda e: e.p.k8s.service_endpoints("n", "x"), {"k8s_get": refused()}, StatusError),
        corrupt=Case(lambda e: e.p.k8s.service_endpoints("n", "x"), {"k8s_get": {"spec": {"ports": "x"}}}, JSONError),
        bad=Case(lambda e: e.p.k8s.service_endpoints("n", "x,y"), expect=InvalidValue),
    ),
    "Kubernetes.health": Entry(
        "question",
        failure=Case(lambda e: e.p.k8s.health(), {"k8s_health": refused()}, StatusError),
        corrupt=Case(lambda e: e.p.k8s.health(), {"k8s_health": (False, "[-]\n")}, JSONError),
        static="the API server has readyz and livez since Kubernetes 1.16: no missing case",
    ),
    "Health.from_raw": Entry(
        "other", corrupt=Case(lambda e: Health.from_raw(True, "[+]etcd\n", True, ""), expect=JSONError)
    ),
    "Kubernetes.kubelet_config": Entry(
        "question",
        missing=Case(lambda e: e.p.k8s.kubelet_config("nosuch"), expect=None),
        failure=Case(lambda e: e.p.k8s.kubelet_config("w1"), {"k8s_node_proxy": refused(503)}, StatusError),
        corrupt=Case(
            lambda e: e.p.k8s.kubelet_config("w1"), {"k8s_node_proxy": {"kubeletconfig": {"maxPods": "x"}}}, JSONError
        ),
        bad=Case(lambda e: e.p.k8s.kubelet_config("a/b"), expect=InvalidValue),
    ),
    "KubeletConfig.from_raw": Entry(
        "other",
        corrupt=Case(
            lambda e: KubeletConfig.from_raw("w1", {"kubeletconfig": {"featureGates": {"A": 1}}}), expect=JSONError
        ),
    ),
    "Kubernetes.nodes": Entry(
        "question",
        missing=Case(lambda e: e.p.k8s.nodes(), expect=[]),
        failure=Case(lambda e: e.p.k8s.nodes(), {"k8s_list": refused()}, StatusError),
    ),
    "Kubernetes.workload": Entry(
        "question",
        missing=Case(lambda e: e.p.k8s.workload("Deployment", "x", "n"), expect=None),
        failure=Case(lambda e: e.p.k8s.workload("Deployment", "x", "n"), {"k8s_get": refused()}, StatusError),
        bad=Case(lambda e: e.p.k8s.workload("Pod", "x", "n"), expect=InvalidValue),  # ty: ignore[invalid-argument-type]
    ),
    "Kubernetes.workloads": Entry(
        "question",
        missing=Case(lambda e: e.p.k8s.workloads("Deployment", "n"), expect=[]),
        failure=Case(lambda e: e.p.k8s.workloads("Deployment", "n"), {"k8s_list": refused()}, StatusError),
    ),
    "Kubernetes.events": Entry(
        "question",
        missing=Case(lambda e: e.p.k8s.events("n"), expect=[]),
        failure=Case(lambda e: e.p.k8s.events("n"), {"k8s_list": refused()}, StatusError),
    ),
    # Kubernetes actions
    "Kubernetes.apply": Entry(
        "action",
        failure=Case(
            lambda e: e.p.k8s.apply({"apiVersion": "v1", "kind": "Pod", "metadata": {"name": "x"}}),
            {"k8s_apply": refused(422)},
            StatusError,
        ),
        bad=Case(lambda e: e.p.k8s.apply("{"), expect=InvalidValue),
        refused=Case(
            lambda e: e.p.k8s.apply({"apiVersion": "v1", "kind": "Pod", "metadata": {"name": "x"}}), expect=Refused
        ),
        static="an apply makes the object: no object to miss",
    ),
    "Kubernetes.create_namespace": Entry(
        "action",
        failure=Case(lambda e: e.p.k8s.create_namespace("n"), {"k8s_apply": refused()}, StatusError),
        refused=Case(lambda e: e.p.k8s.create_namespace("n"), expect=Refused),
        static="it makes the namespace: no object to miss",
    ),
    **{
        f"Kubernetes.{name}": Entry(
            "action",
            missing=Case(call, K8S_GONE, KubeNotFound),
            ignored=Case(call_ignored, K8S_GONE, RETURNS),
            failure=Case(call, K8S_REFUSES_PATCH, StatusError),
            refused=Case(call, expect=Refused),
        )
        for name, call, call_ignored in (
            (
                "set_labels",
                lambda e: e.p.k8s.set_labels("v1", "Node", "w1", {"a": "b"}),
                lambda e: e.p.k8s.set_labels("v1", "Node", "w1", {"a": "b"}, ignore_not_found=True),
            ),
            (
                "set_annotations",
                lambda e: e.p.k8s.set_annotations("v1", "Node", "w1", {"a": "b"}),
                lambda e: e.p.k8s.set_annotations("v1", "Node", "w1", {"a": "b"}, ignore_not_found=True),
            ),
            (
                "patch",
                lambda e: e.p.k8s.patch("v1", "Node", "w1", {"a": 1}),
                lambda e: e.p.k8s.patch("v1", "Node", "w1", {"a": 1}, ignore_not_found=True),
            ),
            (
                "scale",
                lambda e: e.p.k8s.scale("Deployment", "x", "n", 1),
                lambda e: e.p.k8s.scale("Deployment", "x", "n", 1, ignore_not_found=True),
            ),
            (
                "rollout_restart",
                lambda e: e.p.k8s.rollout_restart("Deployment", "x", "n"),
                lambda e: e.p.k8s.rollout_restart("Deployment", "x", "n", ignore_not_found=True),
            ),
            ("cordon", lambda e: e.p.k8s.cordon("w1"), lambda e: e.p.k8s.cordon("w1", ignore_not_found=True)),
        )
    },
    "Kubernetes.uncordon": Entry(
        "action",
        missing=Case(lambda e: e.p.k8s.uncordon("w1"), K8S_GONE, KubeNotFound),
        ignored=Case(lambda e: e.p.k8s.uncordon("w1", ignore_not_found=True), K8S_GONE, RETURNS),
        failure=Case(
            lambda e: e.p.k8s.uncordon("w1"),
            {"k8s_get": {"metadata": {}, "spec": {"unschedulable": True}}, "k8s_patch": refused(422)},
            StatusError,
        ),
        refused=Case(lambda e: e.p.k8s.uncordon("w1"), expect=Refused),
    ),
    "Kubernetes.delete": Entry(
        "action",
        missing=Case(
            lambda e: e.p.k8s.delete("v1", "Pod", "x", "n"),
            {"k8s_delete": raising(KubeNotFound(404, "NotFound", "no pod x"))},
            KubeNotFound,
        ),
        ignored=Case(
            lambda e: e.p.k8s.delete("v1", "Pod", "x", "n", ignore_not_found=True),
            {"k8s_delete": raising(KubeNotFound(404, "NotFound", "no pod x"))},
            None,
        ),
        failure=Case(lambda e: e.p.k8s.delete("v1", "Pod", "x", "n"), {"k8s_delete": refused()}, StatusError),
        bad=Case(lambda e: e.p.k8s.delete("v1", "pods", "x"), expect=InvalidValue),
        refused=Case(lambda e: e.p.k8s.delete("v1", "Pod", "x", "n"), expect=Refused),
        static="the WaitTimeout of wait= is in the client below the fakes: tests/test_kube.py",
    ),
    # Waits
    "Wait.node_ready": Entry(
        "action",
        static="a wait has no object to miss: it waits until the state comes",
        failure=Case(lambda e: e.p.wait.node_ready("w1", timeout=0.05), expect=WaitTimeout),
        unchecked=Case(lambda e: e.p.wait.node_ready("w1", timeout=0.05, check=False), expect=RETURNS),
    ),
    "Wait.pods_settled": Entry(
        "action",
        static="a wait has no object to miss: it waits until the state comes",
        failure=Case(
            lambda e: e.p.wait.pods_settled("w1", timeout=0.05, interval=0.01), {"k8s_list": [PENDING]}, WaitTimeout
        ),
        unchecked=Case(
            lambda e: e.p.wait.pods_settled("w1", timeout=0.05, interval=0.01, check=False),
            {"k8s_list": [PENDING]},
            RETURNS,
        ),
    ),
    "Wait.pods_ready": Entry(
        "action",
        static="a wait has no object to miss: it waits until the state comes",
        failure=Case(
            lambda e: e.p.wait.pods_ready("n", timeout=0.05, interval=0.01), {"k8s_list": [PENDING]}, WaitTimeout
        ),
        unchecked=Case(
            lambda e: e.p.wait.pods_ready("n", timeout=0.05, interval=0.01, check=False),
            {"k8s_list": [PENDING]},
            RETURNS,
        ),
        bad=Case(lambda e: e.p.wait.pods_ready("n", min_count=-1), expect=InvalidValue),
    ),
    "Wait.new_boot": Entry(
        "action",
        static="a wait has no object to miss: it waits until the state comes",
        failure=Case(lambda e: e.p.wait.new_boot("w1", "b1", timeout=0.05, interval=0.01), expect=WaitTimeout),
        unchecked=Case(lambda e: e.p.wait.new_boot("w1", "b1", timeout=0.05, interval=0.01, check=False), expect=False),
    ),
    "Wait.until": Entry(
        "action",
        static="a wait has no object to miss: it waits until the state comes",
        failure=Case(lambda e: e.p.wait.until(lambda: False, timeout=0.05, interval=0.01), expect=WaitTimeout),
        unchecked=Case(lambda e: e.p.wait.until(lambda: False, timeout=0.05, interval=0.01, check=False), expect=None),
        bad=Case(lambda e: e.p.wait.until(lambda: True, timeout="5x"), expect=InvalidValue),
    ),
    # Node
    "Node.devices": Entry(
        "question",
        missing=Case(lambda e: w1(e).devices(), expect=[]),
        failure=Case(lambda e: w1(e).devices(), run({"/sys/class/net": DENIED}), CommandFailed),
        corrupt=Case(
            lambda e: w1(e).devices(),
            run(
                {
                    "ls -1": ok("eth0\n"),
                    "find": ok("/sys/class/net/eth0/device\t../a\n"),
                    "grep": ok("/sys/class/net/eth0/device/numa_node:x\n"),
                }
            ),
            JSONError,
        ),
    ),
    "Node.facts": Entry(
        "question",
        failure=Case(lambda e: w1(e).facts(), run({"uname": DENIED}), CommandFailed),
        corrupt=Case(lambda e: w1(e).facts(), run({"uname": ok("x\n")}), JSONError),
        static="each Linux node has facts: there is nothing to miss",
    ),
    "Node.conntrack": Entry(
        "question",
        missing=Case(
            lambda e: w1(e).conntrack(),
            run({"grep": fails("grep: /proc/sys/net/netfilter/nf_conntrack_count: No such file or directory\n", 2)}),
            None,
        ),
        failure=Case(lambda e: w1(e).conntrack(), run({"grep": fails("grep: x: Permission denied", 2)}), CommandFailed),
        corrupt=Case(
            lambda e: w1(e).conntrack(),
            run(
                {
                    "grep": ok(
                        "/proc/sys/net/netfilter/nf_conntrack_count:x\n/proc/sys/net/netfilter/nf_conntrack_max:1\n"
                    )
                }
            ),
            JSONError,
        ),
    ),
    "Node.kernel_modules": Entry(
        "question",
        missing=Case(
            lambda e: w1(e).kernel_modules(), run({"/proc/modules": fails("cat: /proc/modules: No such file")}), []
        ),
        failure=Case(lambda e: w1(e).kernel_modules(), run({"/proc/modules": DENIED}), CommandFailed),
        corrupt=Case(lambda e: w1(e).kernel_modules(), run({"/proc/modules": ok("x\n")}), JSONError),
    ),
    "Node.netns_of": Entry("other", bad=Case(lambda e: w1(e).netns_of(0), expect=InvalidValue)),
    "Node.load_module": Entry(
        "action",
        missing=Case(
            lambda e: w1(e).load_module("nosuch"),
            run({"modprobe": fails("modprobe: FATAL: Module nosuch not found in directory /lib/modules/6.1.0\n")}),
            NotFound,
        ),
        failure=Case(lambda e: w1(e).load_module("dummy"), run({"modprobe": DENIED}), CommandFailed),
        corrupt=Case(lambda e: w1(e).load_module("dummy"), run({"/proc/modules": ok("x\n")}), JSONError),
        bad=Case(lambda e: w1(e).load_module("a b"), expect=InvalidValue),
        refused=Case(lambda e: w1(e).load_module("dummy"), expect=Refused),
    ),
    "Node.unload_module": Entry(
        "action",
        missing=Case(
            lambda e: w1(e).unload_module("nosuch"),
            run({"modprobe": fails("modprobe: FATAL: Module nosuch not found.\n")}),
            NotFound,
        ),
        failure=Case(
            lambda e: w1(e).unload_module("dummy"),
            run({"modprobe": fails("modprobe: FATAL: Module dummy is in use.\n")}),
            CommandFailed,
        ),
        corrupt=Case(lambda e: w1(e).unload_module("dummy"), run({"/proc/modules": ok("x\n")}), JSONError),
        bad=Case(lambda e: w1(e).unload_module("a/b"), expect=InvalidValue),
        refused=Case(lambda e: w1(e).unload_module("dummy"), expect=Refused),
    ),
    "Node.sysctl": Entry(
        "question",
        missing=Case(
            lambda e: w1(e).sysctl(["net.nosuch"]),
            run({"grep": fails("grep: /proc/sys/net/nosuch: No such file or directory\n", 2)}),
            {"net.nosuch": None},
        ),
        failure=Case(
            lambda e: w1(e).sysctl(["net.ipv4.tcp_fastopen_key"]),
            run({"grep": fails("grep: /proc/sys/net/ipv4/tcp_fastopen_key: Permission denied\n", 2)}),
            CommandFailed,
        ),
        bad=Case(lambda e: w1(e).sysctl(["net/../../etc/shadow"]), expect=InvalidValue),
        static="a sysctl file has text: there is no wrong form",
    ),
    "Node.set_sysctl": Entry(
        "action",
        missing=Case(
            lambda e: w1(e).set_sysctl("net.nosuch", "1"),
            run({"grep": fails("grep: /proc/sys/net/nosuch: No such file or directory\n", 2)}),
            NotFound,
        ),
        failure=Case(
            lambda e: w1(e).set_sysctl("net.ipv4.ip_forward", "x"),
            run({"tee": fails("tee: /proc/sys/net/ipv4/ip_forward: Invalid argument\n")}),
            CommandFailed,
        ),
        bad=Case(lambda e: w1(e).set_sysctl("net.ipv4.ip_forward", "1\n2"), expect=InvalidValue),
        refused=Case(lambda e: w1(e).set_sysctl("net.ipv4.ip_forward", "1"), expect=Refused),
        static="a write gives no output to read: there is no wrong form",
    ),
    "Node.kernel_cmdline": Entry(
        "question",
        failure=Case(lambda e: w1(e).kernel_cmdline(), run({"/proc/cmdline": DENIED}), CommandFailed),
        static="each Linux node has /proc/cmdline: there is nothing to miss",
    ),
    "Node.cgroup_version": Entry(
        "question",
        failure=Case(lambda e: w1(e).cgroup_version(), run({"/sys/fs/cgroup": DENIED}), CommandFailed),
        corrupt=Case(lambda e: w1(e).cgroup_version(), run({"/sys/fs/cgroup": ok("ext4\n")}), JSONError),
        static="each Linux node has a cgroup version: there is nothing to miss",
    ),
    "Node.mlnx_ofed_version": Entry(
        "question",
        failure=Case(lambda e: w1(e).mlnx_ofed_version(), run({"ofed_info": fails("not found", 127)}), CommandFailed),
        corrupt=Case(lambda e: w1(e).mlnx_ofed_version(), run({"ofed_info": ok("\n")}), JSONError),
        static="a tool that is not installed is a failure (exit code 127): there is nothing to miss",
    ),
    "Node.run": Entry(
        "action",
        missing=Case(
            lambda e: w1(e).run("true", cwd="/nope"),
            run({"cd --": fails("ktest-api: /nope is not a directory on w1")}),
            NotFound,
        ),
        failure=Case(lambda e: w1(e).run("false"), run({"false": fails("")}), CommandFailed),
        unchecked=Case(lambda e: w1(e).run("false", check=False), run({"false": fails("")}), RETURNS),
        bad=Case(lambda e: w1(e).run(["ls"], cwd="/tmp"), expect=InvalidValue),
    ),
    "Node.boot_id": Entry(
        "question",
        failure=Case(lambda e: w1(e).boot_id(), {"boot_id": raising(Unreachable("ssh: no route"))}, Unreachable),
        static="each running node has a boot ID",
    ),
    "Node.reachable": Entry(
        "question",
        missing=Case(lambda e: w1(e).reachable(), {"exec": raising(Unreachable("ssh: no route"))}, False),
        bad=Case(lambda e: w1(e).reachable(timeout="5x"), expect=InvalidValue),
    ),
    "Node.reboot": Entry(
        "action",
        failure=Case(lambda e: w1(e).reboot(via=lambda: None, timeout=0.01), expect=WaitTimeout),
        refused=Case(lambda e: w1(e).reboot(via=lambda: throw(AssertionError("via() is called"))), expect=Refused),
        static="the node is the object that is called: there is nothing to miss",
    ),
    "Node.pull": Entry(
        "action",
        missing=Case(
            lambda e: w1(e).pull("/nope", "/tmp/x"),
            run({"tar": fails("tar: /nope: No such file", 2), **NO_PATH}),
            NotFound,
        ),
        failure=Case(lambda e: w1(e).pull("/x", "/tmp/x"), run({"tar": DENIED}), CommandFailed),
        corrupt=Case(lambda e: w1(e).pull("/x", "/tmp/ktest-contract-pull"), run({"tar": ok("not tar")}), JSONError),
    ),
    "Node.replace_file": Entry(
        "action",
        missing=Case(
            lambda e: w1(e).replace_file("/x", b"new"),
            run({"stat -L -- /x": fails("stat: cannot statx: No such file or directory")}),
            NotFound,
        ),
        failure=Case(lambda e: w1(e).replace_file("/x", b"new"), run({"mountinfo": fails("denied", 2)}), CommandFailed),
        bad=Case(lambda e: w1(e).replace_file("/x", b"new", mode="rw-r--r--"), expect=InvalidValue),
        refused=Case(lambda e: w1(e).replace_file("/x", b"new"), expect=Refused),
    ),
    "Node.restore_file": Entry(
        "action",
        missing=Case(
            lambda e: w1(e).restore_file("/x"),
            run({"stat -L": fails("stat: cannot statx: No such file or directory")}),
            NotFound,
        ),
        ignored=Case(
            lambda e: w1(e).restore_file("/x", ignore_not_found=True),
            run({"stat -L": fails("stat: cannot statx: No such file or directory")}),
            None,
        ),
        failure=Case(lambda e: w1(e).restore_file("/x"), run({"mv -f": DENIED}), CommandFailed),
        refused=Case(lambda e: w1(e).restore_file("/x", ignore_not_found=True), expect=Refused),
    ),
    "Node.file": Entry(
        "question",
        missing=Case(lambda e: w1(e).file("/x"), run({"cat": fails("cat: /x: No such file or directory")}), None),
        failure=Case(lambda e: w1(e).file("/x"), run({"cat": DENIED}), CommandFailed),
    ),
    "Node.has_file": Entry(
        "question",
        missing=Case(
            lambda e: w1(e).has_file("/x"),
            run({"stat -L": fails("stat: cannot statx: No such file or directory")}),
            False,
        ),
        failure=Case(lambda e: w1(e).has_file("/x"), run({"stat -L": DENIED}), CommandFailed),
    ),
    "Node.real_path": Entry(
        "question",
        missing=Case(lambda e: w1(e).real_path("/x"), run({"realpath": fails("realpath: /x: No such file")}), None),
        failure=Case(lambda e: w1(e).real_path("/x"), run({"realpath": DENIED}), CommandFailed),
    ),
    "Node.processes": Entry(
        "question",
        missing=Case(
            lambda e: w1(e).processes("^nosuch$"), run({"ps -eo": ok("  1  0 99 Ss systemd        /sbin/init\n")}), []
        ),
        failure=Case(lambda e: w1(e).processes("x"), run({"ps -eo": DENIED}), CommandFailed),
        corrupt=Case(lambda e: w1(e).processes("x"), run({"ps -eo": ok("x y\n")}), JSONError),
        bad=Case(lambda e: w1(e).processes("("), expect=InvalidValue),
    ),
    "Node.cni_configs": Entry(
        "question",
        missing=Case(
            lambda e: w1(e).cni_configs(),
            run(
                {
                    "find -L": fails("find: '/etc/cni/net.d': No such file or directory"),
                    "stat -L": fails("No such file"),
                }
            ),
            None,
        ),
        failure=Case(
            lambda e: w1(e).cni_configs(), run({"find -L": ok("10-x.conflist\n"), "cat": DENIED}), CommandFailed
        ),
        corrupt=Case(
            lambda e: w1(e).cni_configs(), run({"find -L": ok("10-x.conflist\n"), "cat": ok("{}")}), JSONError
        ),
    ),
    "Node.mounts": Entry(
        "question",
        failure=Case(lambda e: w1(e).mounts(), run({"mountinfo": DENIED}), CommandFailed),
        corrupt=Case(lambda e: w1(e).mounts(), run({"mountinfo": ok("22 1 8:1 / / rw\n")}), JSONError),
        static="each Linux system has /proc/self/mountinfo and the mount /: there is nothing to miss",
    ),
    "Node.filesystems": Entry(
        "question",
        missing=Case(
            lambda e: w1(e).filesystems(),
            run({"df": ok("Type 1B-blocks Used Avail Inodes IUsed Mounted on Filesystem\n")}),
            [],
        ),
        failure=Case(lambda e: w1(e).filesystems(), run({"df": DENIED}), CommandFailed),
        corrupt=Case(lambda e: w1(e).filesystems(), run({"df": ok("Type Mounted on Filesystem\nx y\n")}), JSONError),
    ),
    "Node.certificate": Entry(
        "question",
        missing=Case(
            lambda e: w1(e).certificate("/x"), run({"openssl": fails("Could not open file: No such file")}), None
        ),
        failure=Case(lambda e: w1(e).certificate("/x"), run({"openssl": DENIED}), CommandFailed),
        corrupt=Case(lambda e: w1(e).certificate("/x"), run({"openssl": ok("garbage")}), JSONError),
    ),
    # The journal and systemd
    "NodeJournal.entries": Entry(
        "question",
        missing=Case(
            lambda e: w1(e).journal.entries(boot=-9),
            run({"journalctl": fails("No journal boot entry found for the specified boot (-9).")}),
            None,
        ),
        failure=Case(lambda e: w1(e).journal.entries(), run({"journalctl": DENIED}), CommandFailed),
        corrupt=Case(lambda e: w1(e).journal.entries(), run({"journalctl": ok("not json\n")}), JSONError),
        bad=Case(lambda e: w1(e).journal.entries(match="("), expect=InvalidValue),
    ),
    "NodeJournal.boots": Entry(
        "question",
        missing=Case(lambda e: w1(e).journal.boots(), run({"journalctl": fails("-- No entries --")}), []),
        failure=Case(lambda e: w1(e).journal.boots(), run({"journalctl": DENIED}), CommandFailed),
        corrupt=Case(lambda e: w1(e).journal.boots(), run({"journalctl": ok("x " * 10 + "\n")}), JSONError),
    ),
    "NodeJournal.kernel_problems": Entry(
        "question",
        missing=Case(
            lambda e: w1(e).journal.kernel_problems(boot=-9),
            run({"journalctl": fails("No journal boot entry found for the specified boot (-9).")}),
            None,
        ),
        failure=Case(lambda e: w1(e).journal.kernel_problems(), run({"journalctl": DENIED}), CommandFailed),
    ),
    "Systemd.boot_timeline": Entry(
        "question",
        missing=Case(
            lambda e: timeline_parts(w1(e).systemd.boot_timeline(units=["nosuch"], files=["/x"], processes=["p"])),
            run(
                {
                    "random/boot_id": HEAD,
                    "-- nosuch": ok("Id=nosuch.service\nLoadState=not-found\n"),
                    "stat -c": fails("stat: cannot statx '/x': No such file or directory"),
                    "pgrep": fails("", 1),
                }
            ),
            ({"nosuch.service": None}, {"/x": None}, {"p": None}),
        ),
        failure=Case(
            lambda e: w1(e).systemd.boot_timeline(), run({"random/boot_id": HEAD, "list-units": DENIED}), CommandFailed
        ),
        corrupt=Case(lambda e: w1(e).systemd.boot_timeline(), run({"random/boot_id": ok("x\n")}), JSONError),
        bad=Case(lambda e: w1(e).systemd.boot_timeline(units=["a b"]), expect=InvalidValue),
    ),
    "Systemd.unit": Entry(
        "question",
        missing=Case(
            lambda e: w1(e).systemd.unit("nosuch"), run({"-- nosuch": ok("Id=nosuch.service\nLoadState=not-found\n")})
        ),
        failure=Case(lambda e: w1(e).systemd.unit("kubelet"), run({"systemctl": DENIED}), CommandFailed),
        corrupt=Case(
            lambda e: w1(e).systemd.unit("kubelet"),
            run({"systemctl": ok("Id=kubelet.service\nNRestarts=x\n")}),
            JSONError,
        ),
        bad=Case(lambda e: w1(e).systemd.unit("kube*"), expect=InvalidValue),
    ),
    "Systemd.restart": Entry(
        "action",
        missing=Case(
            lambda e: w1(e).systemd.restart("nosuch"),
            run({"systemctl restart": fails("Failed to restart nosuch.service: Unit nosuch.service not found.", 5)}),
            NotFound,
        ),
        failure=Case(
            lambda e: w1(e).systemd.restart("kubelet"),
            run({"systemctl restart": fails("Job for kubelet.service failed because the control process exited.")}),
            CommandFailed,
        ),
        bad=Case(lambda e: w1(e).systemd.restart("kube*"), expect=InvalidValue),
        refused=Case(lambda e: w1(e).systemd.restart("kubelet"), expect=Refused),
        static="systemctl restart gives no output to read: there is no wrong form",
    ),
    "Systemd.unit_timeline": Entry(
        "question",
        missing=Case(
            lambda e: w1(e).systemd.unit_timeline(),
            run({"list-units": ok("init.scope loaded active running System\n"), "show": ok("Id=init.scope\n")}),
            [],
        ),
        failure=Case(lambda e: w1(e).systemd.unit_timeline(), run({"list-units": DENIED}), CommandFailed),
    ),
    # Network namespaces
    "NetNS.run": Entry(
        "action",
        gone=Case(lambda e: pod_netns(e).run(["true"]), NO_SANDBOX, NotFound),
        failure=Case(lambda e: w1(e).netns.run(["false"]), run({"false": fails("")}), CommandFailed),
        unchecked=Case(lambda e: w1(e).netns.run(["false"], check=False), run({"false": fails("")}), RETURNS),
    ),
    "NetNS.iptables": Entry(
        "question",
        gone=Case(lambda e: pod_netns(e).iptables(), NO_SANDBOX, NotFound),
        failure=Case(lambda e: w1(e).netns.iptables(), run({"iptables-save": DENIED}), CommandFailed),
        bad=Case(lambda e: w1(e).netns.iptables("x"), expect=InvalidValue),  # ty: ignore[invalid-argument-type]
        static="each namespace has each table: an empty table has no chains",
    ),
    "NetNS.nftables": Entry(
        "question",
        gone=Case(lambda e: pod_netns(e).nftables(), NO_SANDBOX, NotFound),
        failure=Case(lambda e: w1(e).netns.nftables(), run({"nft -j": DENIED}), CommandFailed),
        corrupt=Case(lambda e: w1(e).netns.nftables(), run({"nft -j": ok("not json")}), JSONError),
        static="each namespace has a ruleset: an empty ruleset gives empty lists",
    ),
    "NftRuleset.from_raw": Entry(
        "other",
        corrupt=Case(lambda e: NftRuleset.from_raw({"nftables": [{"rule": {"handle": "x"}}]}), expect=JSONError),
    ),
    "NetNS.interfaces": Entry(
        "question",
        missing=Case(lambda e: w1(e).netns.interfaces(), expect=[]),
        gone=Case(lambda e: pod_netns(e).interfaces(), NO_SANDBOX, NotFound),
        failure=Case(lambda e: w1(e).netns.interfaces(), run({"ip -j": DENIED}), CommandFailed),
        corrupt=Case(lambda e: w1(e).netns.interfaces(), run({"ip -j": ok("not json")}), JSONError),
    ),
    "NetNS.interface": Entry(
        "question",
        missing=Case(lambda e: w1(e).netns.interface("nosuch"), run({"ip -j": ok(IP_ADDR)}), None),
        failure=Case(lambda e: w1(e).netns.interface("eth0"), run({"ip -j": DENIED}), CommandFailed),
        bad=Case(lambda e: w1(e).netns.interface("a/b"), expect=InvalidValue),
    ),
    "NetNS.address_of": Entry(
        "question",
        missing=Case(lambda e: w1(e).netns.address_of("lo"), run({"ip -j": ok(NO_IPV4)}), None),
        failure=Case(lambda e: w1(e).netns.address_of(), run({"ip -j": DENIED}), CommandFailed),
        bad=Case(lambda e: w1(e).netns.address_of("a/b"), expect=InvalidValue),
    ),
    "NetNS.tc": Entry(
        "question",
        missing=Case(lambda e: w1(e).netns.tc("nosuch"), run({"tc -j": fails('Cannot find device "nosuch"')}), None),
        failure=Case(lambda e: w1(e).netns.tc("eth0"), run({"tc -j": DENIED}), CommandFailed),
        corrupt=Case(lambda e: w1(e).netns.tc("eth0"), run({"tc -j": ok("not json")}), JSONError),
        bad=Case(lambda e: w1(e).netns.tc("a/b"), expect=InvalidValue),
    ),
    "NetNS.sockets": Entry(
        "question",
        missing=Case(lambda e: w1(e).netns.sockets(), expect=[]),
        gone=Case(lambda e: pod_netns(e).sockets(), NO_SANDBOX, NotFound),
        failure=Case(lambda e: w1(e).netns.sockets(), run({"ss -H": DENIED}), CommandFailed),
        corrupt=Case(lambda e: w1(e).netns.sockets(), run({"ss -H": ok("tcp LISTEN\n")}), JSONError),
    ),
    "NetNS.routes": Entry(
        "question",
        missing=Case(lambda e: w1(e).netns.routes(), expect=[]),
        gone=Case(lambda e: pod_netns(e).routes(), NO_SANDBOX, NotFound),
        failure=Case(lambda e: w1(e).netns.routes(), run({"ip -j route": DENIED}), CommandFailed),
        corrupt=Case(lambda e: w1(e).netns.routes(), run({"ip -j route": ok('[{"x": 1}]')}), JSONError),
    ),
    "NetNS.route_rules": Entry(
        "question",
        missing=Case(lambda e: w1(e).netns.route_rules(), expect=[]),
        gone=Case(lambda e: pod_netns(e).route_rules(), NO_SANDBOX, NotFound),
        failure=Case(lambda e: w1(e).netns.route_rules(), run({"ip -j rule": DENIED}), CommandFailed),
        corrupt=Case(lambda e: w1(e).netns.route_rules(), run({"ip -j rule": ok('[{"table": "main"}]')}), JSONError),
    ),
    "NetNS.fdb": Entry(
        "question",
        missing=Case(
            lambda e: w1(e).netns.fdb("nosuch"),
            run({"ip -j link": fails('Device "nosuch" does not exist.')}),
            None,
        ),
        gone=Case(lambda e: pod_netns(e).fdb("eth0"), NO_SANDBOX, NotFound),
        failure=Case(lambda e: w1(e).netns.fdb("eth0"), run({"bridge": DENIED}), CommandFailed),
        corrupt=Case(lambda e: w1(e).netns.fdb("eth0"), run({"bridge": ok('[{"x": 1}]')}), JSONError),
        bad=Case(lambda e: w1(e).netns.fdb("-x"), expect=InvalidValue),
    ),
    "NetNS.neighbors": Entry(
        "question",
        missing=Case(lambda e: w1(e).netns.neighbors(), expect=[]),
        gone=Case(lambda e: pod_netns(e).neighbors(), NO_SANDBOX, NotFound),
        failure=Case(lambda e: w1(e).netns.neighbors(), run({"ip -j neigh": DENIED}), CommandFailed),
        corrupt=Case(lambda e: w1(e).netns.neighbors(), run({"ip -j neigh": ok('[{"x": 1}]')}), JSONError),
    ),
    "NetNS.dns": Entry(
        "question",
        gone=Case(lambda e: pod_netns(e).dns("kubernetes.default"), NO_SANDBOX, NotFound),
        failure=Case(lambda e: w1(e).netns.dns("kubernetes.default"), run({"dig": DENIED}), CommandFailed),
        corrupt=Case(lambda e: w1(e).netns.dns("kubernetes.default"), run({"dig": ok("- type: DIG_ERROR")}), JSONError),
        bad=Case(lambda e: w1(e).netns.dns("a;b"), expect=InvalidValue),
        static="a measurement: NXDOMAIN and no reply are data in the DnsAnswer",
    ),
    "NetNS.add_vlan": Entry(
        "action",
        missing=Case(
            lambda e: w1(e).netns.add_vlan("nosuch", 100, "v100"), run({"ip link": NO_IP_DEVICE_TO_SET}), NotFound
        ),
        gone=Case(lambda e: pod_netns(e).add_vlan("eth0", 100, "v100"), NO_SANDBOX, NotFound),
        failure=Case(lambda e: w1(e).netns.add_vlan("eth0", 100, "v100"), run({"ip link": FILE_EXISTS}), CommandFailed),
        bad=Case(lambda e: w1(e).netns.add_vlan("eth0", 4095, "v100"), expect=InvalidValue),
        refused=Case(lambda e: w1(e).netns.add_vlan("eth0", 100, "v100"), expect=Refused),
        static="a change gives no output to read: there is no wrong form",
    ),
    "NetNS.add_address": Entry(
        "action",
        missing=Case(
            lambda e: w1(e).netns.add_address("nosuch", "10.0.0.5/24"), run({"ip addr": NO_IP_DEVICE_TO_SET}), NotFound
        ),
        gone=Case(lambda e: pod_netns(e).add_address("eth0", "10.0.0.5/24"), NO_SANDBOX, NotFound),
        failure=Case(
            lambda e: w1(e).netns.add_address("eth0", "10.0.0.5/24"), run({"ip addr": FILE_EXISTS}), CommandFailed
        ),
        bad=Case(lambda e: w1(e).netns.add_address("eth0", "10.0.0.5"), expect=InvalidValue),
        refused=Case(lambda e: w1(e).netns.add_address("eth0", "10.0.0.5/24"), expect=Refused),
        static="a change gives no output to read: there is no wrong form",
    ),
    "NetNS.set_link": Entry(
        "action",
        missing=Case(lambda e: w1(e).netns.set_link("nosuch", up=True), run({"ip -j": ok(IP_ADDR)}), NotFound),
        gone=Case(lambda e: pod_netns(e).set_link("eth0", up=True), NO_SANDBOX, NotFound),
        failure=Case(
            lambda e: w1(e).netns.set_link("eth0", up=False),
            run({"ip -j": ok(IP_ADDR), "ip link set": DENIED}),
            CommandFailed,
        ),
        corrupt=Case(lambda e: w1(e).netns.set_link("eth0", up=True), run({"ip -j": ok("not json")}), JSONError),
        bad=Case(lambda e: w1(e).netns.set_link("a/b", up=True), expect=InvalidValue),
        refused=Case(lambda e: w1(e).netns.set_link("eth0", up=True), expect=Refused),
    ),
    "NetNS.add_route": Entry(
        "action",
        missing=Case(
            lambda e: w1(e).netns.add_route("10.9.0.0/16", dev="nosuch"), run({"ip -4": NO_IP_DEVICE_TO_SET}), NotFound
        ),
        gone=Case(lambda e: pod_netns(e).add_route("10.9.0.0/16", dev="eth0"), NO_SANDBOX, NotFound),
        failure=Case(
            lambda e: w1(e).netns.add_route("10.9.0.0/16", dev="eth0"), run({"ip -4": FILE_EXISTS}), CommandFailed
        ),
        bad=Case(lambda e: w1(e).netns.add_route("10.9.0.0/16"), expect=InvalidValue),
        refused=Case(lambda e: w1(e).netns.add_route("10.9.0.0/16", dev="eth0"), expect=Refused),
        static="a change gives no output to read: there is no wrong form",
    ),
    "NetNS.move_link": Entry(
        "action",
        missing=Case(lambda e: w1(e).netns.move_link("nosuch", pid_netns(e)), run({"ip -j": ok(IP_ADDR)}), NotFound),
        gone=Case(lambda e: pid_netns(e).move_link("eth0", w1(e).netns), NO_PROCESS, NotFound),
        failure=Case(
            lambda e: w1(e).netns.move_link("eth0", pid_netns(e)),
            run({"ip -j": ok(IP_ADDR), "ip link set": fails("Error: An interface with the same name exists", 2)}),
            CommandFailed,
        ),
        corrupt=Case(lambda e: w1(e).netns.move_link("eth0", pid_netns(e)), run({"ip -j": ok("not json")}), JSONError),
        bad=Case(lambda e: w1(e).netns.move_link("eth0", pid_netns(e), new_name="a/b"), expect=InvalidValue),
        refused=Case(lambda e: w1(e).netns.move_link("eth0", pid_netns(e)), expect=Refused),
    ),
    "NetNS.rename_link": Entry(
        "action",
        missing=Case(lambda e: w1(e).netns.rename_link("nosuch", "eth1"), run({"ip -j": ok(IP_DOWN)}), NotFound),
        gone=Case(lambda e: pid_netns(e).rename_link("eth0", "eth1"), NO_PROCESS, NotFound),
        failure=Case(
            lambda e: w1(e).netns.rename_link("eth0", "eth1"),
            run({"ip -j": ok(IP_DOWN), "ip link set": FILE_EXISTS}),
            CommandFailed,
        ),
        corrupt=Case(lambda e: w1(e).netns.rename_link("eth0", "eth1"), run({"ip -j": ok("not json")}), JSONError),
        bad=Case(lambda e: w1(e).netns.rename_link("eth0", "a b"), expect=InvalidValue),
        refused=Case(lambda e: w1(e).netns.rename_link("eth0", "eth1"), expect=Refused),
    ),
    "NetNS.delete_link": Entry(
        "action",
        missing=Case(lambda e: w1(e).netns.delete_link("nosuch"), run({"ip link": NO_IP_DEVICE_TO_SET}), NotFound),
        ignored=Case(
            lambda e: w1(e).netns.delete_link("nosuch", ignore_not_found=True), run({"ip link": NO_IP_DEVICE_TO_SET})
        ),
        gone=Case(lambda e: pid_netns(e).delete_link("eth0"), NO_PROCESS, NotFound),
        failure=Case(
            lambda e: w1(e).netns.delete_link("lo"),
            run({"ip link": fails("RTNETLINK answers: Operation not supported", 2)}),
            CommandFailed,
        ),
        bad=Case(lambda e: w1(e).netns.delete_link("a/b"), expect=InvalidValue),
        refused=Case(lambda e: w1(e).netns.delete_link("eth0"), expect=Refused),
        static="a change gives no output to read: there is no wrong form",
    ),
    "NetNS.set_mtu": Entry(
        "action",
        missing=Case(lambda e: w1(e).netns.set_mtu("nosuch", 9000), run({"ip -j": ok(IP_ADDR)}), NotFound),
        gone=Case(lambda e: pid_netns(e).set_mtu("eth0", 9000), NO_PROCESS, NotFound),
        failure=Case(
            lambda e: w1(e).netns.set_mtu("eth0", 9000),
            run({"ip -j": ok(IP_ADDR), "ip link set": fails("RTNETLINK answers: Invalid argument", 2)}),
            CommandFailed,
        ),
        corrupt=Case(lambda e: w1(e).netns.set_mtu("eth0", 9000), run({"ip -j": ok("not json")}), JSONError),
        bad=Case(lambda e: w1(e).netns.set_mtu("eth0", 67), expect=InvalidValue),
        refused=Case(lambda e: w1(e).netns.set_mtu("eth0", 9000), expect=Refused),
    ),
    "Probe.run": Entry(
        "action",
        gone=Case(lambda e: w1(e).netns.probe(w1(e).netns.at("lo")).run(), run({"ip -j -d": ok(NO_IPV4)}), NotFound),
        static="a probe is a measurement: a failed ping is data in the result",
    ),
    # The container runtime
    "Cri.version": Entry(
        "question",
        failure=Case(lambda e: w1(e).cri.version(), run({"crictl": DENIED}), CommandFailed),
        static="the runtime is the object that is called: there is nothing to miss",
    ),
    **{
        f"Cri.{q}": Entry(
            "question",
            missing=Case(lambda e, q=q: getattr(w1(e).cri, q)(), run({"crictl": ok(CRI_EMPTY), **CLOCK}), []),
            failure=Case(lambda e, q=q: getattr(w1(e).cri, q)(), run({"crictl": DENIED}), CommandFailed),
            corrupt=Case(lambda e, q=q: getattr(w1(e).cri, q)(), run({"crictl": ok("x"), **CLOCK}), JSONError),
        )
        for q in ("sandboxes", "containers", "images", "stats")
    },
    "Cri.sandbox": Entry(
        "question",
        missing=Case(lambda e: w1(e).cri.sandbox(POD), NO_SANDBOX, None),
        failure=Case(lambda e: w1(e).cri.sandbox(POD), run({"crictl": DENIED}), CommandFailed),
    ),
    "Cri.status": Entry(
        "question",
        missing=Case(lambda e: w1(e).cri.status("c1"), run({"crictl": CRI_NOT_FOUND}), None),
        failure=Case(lambda e: w1(e).cri.status("c1"), run({"crictl": DENIED}), CommandFailed),
        corrupt=Case(lambda e: w1(e).cri.status("c1"), run({"crictl": ok("x"), **CLOCK}), JSONError),
    ),
    "Cri.inspect": Entry(
        "question",
        missing=Case(lambda e: w1(e).cri.inspect("c1"), run({"crictl": CRI_NOT_FOUND}), None),
        failure=Case(lambda e: w1(e).cri.inspect("c1"), run({"crictl": DENIED}), CommandFailed),
        corrupt=Case(lambda e: w1(e).cri.inspect("c1"), run({"crictl": ok("x"), **CLOCK}), JSONError),
    ),
    "Cri.logs": Entry(
        "question",
        missing=Case(lambda e: w1(e).cri.logs("c1"), run({"crictl": CRI_NOT_FOUND}), None),
        failure=Case(lambda e: w1(e).cri.logs("c1"), run({"crictl": DENIED}), CommandFailed),
        bad=Case(lambda e: w1(e).cri.logs("-x"), expect=InvalidValue),
    ),
    "Cri.log_lines": Entry(
        "question",
        missing=Case(lambda e: w1(e).cri.log_lines("c1"), run({"crictl": CRI_NOT_FOUND}), None),
        failure=Case(lambda e: w1(e).cri.log_lines("c1"), run({"crictl": DENIED}), CommandFailed),
        bad=Case(lambda e: w1(e).cri.log_lines("-x"), expect=InvalidValue),
    ),
    **{
        f"Cri.{a}": Entry(
            "action",
            missing=Case(lambda e, a=a: getattr(w1(e).cri, a)("c1"), run({"crictl": CRI_NOT_FOUND}), NotFound),
            ignored=Case(
                lambda e, a=a: getattr(w1(e).cri, a)("c1", ignore_not_found=True), run({"crictl": CRI_NOT_FOUND}), None
            ),
            failure=Case(lambda e, a=a: getattr(w1(e).cri, a)("c1"), run({"crictl": DENIED}), CommandFailed),
            refused=Case(lambda e, a=a: getattr(w1(e).cri, a)("c1", ignore_not_found=True), expect=Refused),
        )
        for a in ("stop", "remove", "stop_sandbox", "remove_sandbox")
    },
    "Cri.exec": Entry(
        "action",
        gone=Case(lambda e: w1(e).cri.exec("c1", ["true"]), run({"crictl": CRI_NOT_FOUND}), NotFound),
        failure=Case(
            lambda e: w1(e).cri.exec("c1", ["false"]),
            run({"crictl": fails("command terminated with exit code 1")}),
            CommandFailed,
        ),
        unchecked=Case(
            lambda e: w1(e).cri.exec("c1", ["false"], check=False),
            run({"crictl": fails("command terminated with exit code 1")}),
            RETURNS,
        ),
        refused=Case(lambda e: w1(e).cri.exec("c1", ["true"], check=False), expect=Refused),
    ),
    "Cri.pull": Entry(
        "action",
        failure=Case(lambda e: w1(e).cri.pull("x"), run({"crictl": DENIED}), CommandFailed),
        corrupt=Case(lambda e: w1(e).cri.pull("x"), run({"crictl": ok("")}), JSONError),
        refused=Case(lambda e: w1(e).cri.pull("x"), expect=Refused),
        static="a pull of an image that the registry does not have fails in crictl: CommandFailed",
    ),
    # Clients of other systems, against the local HTTP server
    "Osb.entry": Entry(
        "question",
        missing=Case(lambda e: osb(e, "missing").entry(w1(e)), expect=None),
        failure=Case(lambda e: osb(e, "denied").entry(w1(e)), expect=OsbError),
        corrupt=Case(lambda e: osb(e, "corrupt").entry(w1(e)), expect=JSONError),
    ),
    "Osb.cold_boot": Entry(
        "action",
        missing=Case(lambda e: osb(e, "missing").cold_boot(w1(e)), expect=NotFound),
        failure=Case(lambda e: osb(e, "denied").cold_boot(w1(e)), expect=OsbError),
        refused=Case(lambda e: osb(e, "denied").cold_boot(w1(e)), expect=Refused),
    ),
    **{
        f"Concourse.{q}": Entry(
            "question",
            missing=Case(lambda e, q=q: getattr(ci(e, "missing"), q)("p", "j", 1), expect=None),
            failure=Case(lambda e, q=q: getattr(ci(e, "denied"), q)("p", "j", 1), expect=ConcourseError),
            corrupt=Case(lambda e, q=q: getattr(ci(e, "corrupt"), q)("p", "j", 1), expect=JSONError),
        )
        for q in ("build_log", "build_log_lines", "build_log_tail")
    },
    "Concourse.builds": Entry(
        "question",
        missing=Case(lambda e: ci(e, "missing").builds("p", "j"), expect=None),
        failure=Case(lambda e: ci(e, "denied").builds("p", "j"), expect=ConcourseError),
        corrupt=Case(lambda e: ci(e, "corrupt").builds("p", "j"), expect=JSONError),
        bad=Case(lambda e: ci(e, "found").builds("p", "j", limit=0), expect=InvalidValue),
    ),
    "Build.from_raw": Entry("other", corrupt=Case(lambda e: Build.from_raw({"name": "1"}), expect=JSONError)),
    "Image.digest": Entry(
        "question",
        gone=Case(lambda e: image(e, "missing").digest, expect=NotFound),
        failure=Case(lambda e: image(e, "denied").digest, expect=RegistryError),
        corrupt=Case(lambda e: image(e, "corrupt").digest, expect=RegistryError),
    ),
    "Image.file": Entry(
        "question",
        gone=Case(lambda e: image(e, "missing").file("/x"), expect=NotFound),
        failure=Case(lambda e: image(e, "denied").file("/x"), expect=RegistryError),
        static="a missing file needs an image with layers: tests/test_registry.py",
    ),
    "Image.extract": Entry(
        "action",
        gone=Case(lambda e: image(e, "missing").extract("/x", "/tmp/x"), expect=NotFound),
        failure=Case(lambda e: image(e, "denied").extract("/x", "/tmp/x"), expect=RegistryError),
        static="a missing file needs an image with layers: tests/test_registry.py",
    ),
    "Repository.versions": Entry(
        "question",
        missing=Case(lambda e: Repository(f"http://{e.url}/repo/").versions("nosuch"), expect=[]),
        gone=Case(lambda e: Repository(f"http://{e.url}/missing/").versions("cni"), expect=NotFound),
        failure=Case(lambda e: Repository(f"http://{e.url}/denied/").versions("cni"), expect=DebError),
    ),
    "Repository.package": Entry(
        "question",
        missing=Case(lambda e: Repository(f"http://{e.url}/repo/").package("nosuch"), expect=None),
        gone=Case(lambda e: Repository(f"http://{e.url}/missing/").package("cni"), expect=NotFound),
        failure=Case(lambda e: Repository(f"http://{e.url}/denied/").package("cni"), expect=DebError),
    ),
    "Package.files": Entry(
        "question",
        gone=Case(lambda e: Package(f"http://{e.url}/missing.deb").files(), expect=NotFound),
        failure=Case(lambda e: Package(f"http://{e.url}/denied.deb").files(), expect=DebError),
        corrupt=Case(lambda e: Package(f"http://{e.url}/corrupt.deb").files(), expect=DebError),
    ),
    "Package.file": Entry(
        "question",
        gone=Case(lambda e: Package(f"http://{e.url}/missing.deb").file("/x"), expect=NotFound),
        failure=Case(lambda e: Package(f"http://{e.url}/denied.deb").file("/x"), expect=DebError),
        static="a missing file needs a real package: tests/test_deb.py",
    ),
    "Package.extract": Entry(
        "action",
        gone=Case(lambda e: Package(f"http://{e.url}/missing.deb").extract("/x", "/tmp/x"), expect=NotFound),
        failure=Case(lambda e: Package(f"http://{e.url}/denied.deb").extract("/x", "/tmp/x"), expect=DebError),
        static="a missing file needs a real package: tests/test_deb.py",
    ),
}


# The actions that Limits.read_only does not refuse, and why. Each other action has a refused case.
NOT_WRITE_ACTIONS = {
    "Handle.undo": "it undoes a change that the client made: a read-only client makes no change",
    "Node.run": "it runs any command: Limits cannot judge it",
    "NetNS.run": "it runs any command: Limits cannot judge it",
    "Node.pull": "it reads the node and writes local files only",
    "Probe.run": "a measurement: it sends test packets and changes no state",
    "Wait.node_ready": "a wait: it only reads",
    "Wait.pods_settled": "a wait: it only reads",
    "Wait.pods_ready": "a wait: it only reads",
    "Wait.new_boot": "a wait: it only reads",
    "Wait.until": "a wait: it calls only the function of the caller",
    "Image.extract": "it reads a registry and writes local files only",
    "Package.extract": "it reads a package and writes local files only",
}


# The rule of docs/errors.md for an action whose object is in the asked state already: it changes nothing and
# returns a Handle whose undo() does nothing. Each write action has a class here:
# - "rule": the action follows the rule.
# - "exception": the action does not follow the rule. The text tells why.
# - "no state": the action has no asked state to compare. The text tells why.
DELETE = "a delete keeps NotFound for an object that is not there; ignore_not_found=True skips it"
STOP = "it returns no Handle: ktest-api cannot start a container again; a stop of a stopped container works"
SERVER_DEFAULTS = 'the API server fills defaults: "the same object" cannot be judged reliably'
IN_STATE: dict[str, tuple[Literal["rule", "exception", "no state"], str]] = {
    "Device.create_vfs": ("rule", ""),
    "Device.remove_vfs": ("rule", ""),
    "Device.set_vf": ("rule", ""),
    "Interface.set_feature": ("rule", ""),
    "Interface.set_rings": ("rule", ""),
    "Interface.set_channels": ("rule", ""),
    "Kubernetes.scale": ("rule", ""),
    "Kubernetes.cordon": ("rule", ""),
    "Kubernetes.uncordon": ("rule", ""),
    "Node.load_module": ("rule", ""),
    "Node.unload_module": ("rule", ""),
    "NetNS.add_vlan": ("rule", ""),
    "NetNS.add_address": ("rule", ""),
    "NetNS.set_link": ("rule", ""),
    "NetNS.add_route": ("rule", ""),
    "NetNS.rename_link": ("rule", ""),
    "NetNS.set_mtu": ("rule", ""),
    "Kubernetes.apply": ("exception", SERVER_DEFAULTS),
    "Kubernetes.create_namespace": ("exception", SERVER_DEFAULTS),
    "Kubernetes.set_labels": ("exception", SERVER_DEFAULTS),
    "Kubernetes.set_annotations": ("exception", SERVER_DEFAULTS),
    "Kubernetes.patch": ("exception", SERVER_DEFAULTS),
    "Node.set_sysctl": ("exception", "some sysctls act on each write, for example vm.drop_caches: it always writes"),
    "Node.replace_file": ("exception", "the owner has an open question: it keeps its behavior for now"),
    "NetNS.move_link": (
        "exception",
        "the link is named in the source namespace: a link in the target namespace already gives NotFound",
    ),
    "Kubernetes.delete": ("exception", DELETE),
    "NetNS.delete_link": ("exception", DELETE),
    "Node.restore_file": ("exception", DELETE),
    "Cri.remove": ("exception", DELETE),
    "Cri.remove_sandbox": ("exception", DELETE),
    "Cri.stop": ("exception", STOP),
    "Cri.stop_sandbox": ("exception", STOP),
    "Ansible.play": ("no state", "a play has no asked state: each task of the play judges its own state"),
    "Kubernetes.rollout_restart": ("no state", "an event: each call restarts the pods"),
    "Node.reboot": ("no state", "an event: each call starts a new boot"),
    "Systemd.restart": ("no state", "an event: each call restarts the unit"),
    "Cri.exec": ("no state", "it runs any command in a container"),
    "Cri.pull": ("no state", "each pull asks the registry for the image of the tag"),
    "Osb.cold_boot": ("no state", "an event: each call starts a cold boot"),
}
ERRORS_DOC = (pathlib.Path(__file__).parent.parent / "docs" / "errors.md").read_text()


# --- the tests -------------------------------------------------------------------------------------


def test_each_write_action_has_a_class_for_the_asked_state() -> None:
    writes = {n for n, e in CONTRACT.items() if e.kind == "action" and n not in NOT_WRITE_ACTIONS}
    assert sorted(writes - set(IN_STATE)) == [], "write actions with no class in IN_STATE"
    assert sorted(set(IN_STATE) - writes) == [], "entries in IN_STATE that are not write actions"
    wrong = [n for n, (kind, why) in IN_STATE.items() if (kind == "rule") == bool(why)]
    assert wrong == [], "a rule action has no reason, and each other action has a reason"


def test_a_rule_action_returns_a_handle_and_the_docs_name_each_class() -> None:
    for name, (kind, _) in IN_STATE.items():
        method = name.split(".")[1]
        if kind == "rule":
            assert inspect.signature(function(name)).return_annotation in (Handle, "Handle"), name
        if kind != "no state":
            assert f".{method}(" in ERRORS_DOC, f"docs/errors.md does not name {method}()"


def test_the_table_lists_each_public_method() -> None:
    public = {name for name, _, _ in public_functions()}
    assert sorted(public - set(CONTRACT)) == [], "public methods with no entry in CONTRACT"
    assert sorted(set(CONTRACT) - public) == [], "entries in CONTRACT for methods that do not exist"


def test_each_entry_follows_the_rules() -> None:
    wrong = []
    for name, entry in CONTRACT.items():
        cases = {c: getattr(entry, c) for c in CASES if getattr(entry, c) is not None}
        if entry.kind != "other" and not cases and not entry.static:
            wrong.append(f"{name}: a question or an action needs a case, or a static reason")
        if entry.kind == "question" and not {"missing", "gone"} & set(cases) and not entry.static:
            wrong.append(f"{name}: a question needs a missing case, or a static reason")
        if entry.kind == "action" and "missing" not in cases and "gone" not in cases and not entry.static:
            wrong.append(f"{name}: an action needs a missing case, or a static reason")
        for what, case in cases.items():
            raises = inspect.isclass(case.expect) and issubclass(case.expect, BaseException)
            if what == "missing" and entry.kind == "action" and not (raises and issubclass(case.expect, NotFound)):
                wrong.append(f"{name}: an action raises NotFound for a missing object")
            if what == "missing" and entry.kind == "question" and raises:
                wrong.append(f"{name}: a question does not raise for a missing object")
            if what == "gone" and not (raises and issubclass(case.expect, NotFound)):
                wrong.append(f"{name}: a call on an object that is gone raises NotFound")
            if what in ("failure", "corrupt") and not (raises and not issubclass(case.expect, NotFound)):
                wrong.append(f"{name}: a {what} case raises an error other than NotFound")
            if what == "corrupt" and not issubclass(case.expect, (JSONError, RegistryError, DebError)):
                wrong.append(f"{name}: corrupt output raises JSONError, or the error of its client")
            if what == "bad" and case.expect is not RETURNS and case.expect is not InvalidValue:
                wrong.append(f"{name}: a value of a wrong form raises InvalidValue")
            if what in ("ignored", "unchecked") and raises:
                wrong.append(f"{name}: {what} returns in place of raising")
            if what == "refused" and case.expect is not Refused:
                wrong.append(f"{name}: read_only raises Refused")
        if entry.kind == "action" and entry.refused is None and name not in NOT_WRITE_ACTIONS:
            wrong.append(f"{name}: an action needs a refused case (read_only), or an entry in NOT_WRITE_ACTIONS")
    assert not wrong, wrong


# --- C5: check=False gives the Result or the WaitResult of the failure -----------------------------------------

# The actions with check= whose check=False value is not a Result or a WaitResult, and why.
CHECK_FALSE_VALUE = {
    "Wait.new_boot": "it returns a bool (True on a new boot, False on stop or timeout)",
    "Wait.until": "it gives the last value of fn (None or False): fn gives the result, not ktest-api",
}


def test_each_action_with_check_has_an_unchecked_case() -> None:
    found = [n for n, fn, _ in public_functions() if "check" in inspect.signature(fn).parameters]
    assert "Node.run" in found
    missing = [n for n in found if n not in CONTRACT or CONTRACT[n].unchecked is None]
    assert missing == [], f"add an unchecked case (check=False on a failure) to CONTRACT: {missing}"
    assert sorted(set(CHECK_FALSE_VALUE) - set(found)) == []


def all_cases() -> Iterator[Any]:
    for name, entry in CONTRACT.items():
        for what in CASES:
            case = getattr(entry, what)
            if case is not None:
                yield pytest.param(name, what, case, id=f"{name}-{what}")


@pytest.mark.parametrize(("name", "what", "case"), list(all_cases()))
def test_the_case(name: str, what: str, case: Case, url: str) -> None:
    check_case(name, what, case, url, FakeSSH)


# The stderr lines of ssh and sudo that the SSH client removes (_ssh.NOISE_PATTERNS).
NOISE = (
    "** WARNING: connection is not using a post-quantum key exchange algorithm.\n"
    '** This session may be vulnerable to "store now, decrypt later" attacks.\n'
    "** The server may need to be upgraded. See https://openssh.com/pq.html\n"
    "sudo: unable to resolve host w1: Name or service not known\n"
)


class NoisySSH(FakeSSH):
    """The fake SSH client, with the real ssh.Client.run between: each command gets the NOISE lines at the
    start of its stderr."""

    @override
    def run(
        self,
        _deadline: Deadline,
        n: Any,
        cmd: str | list[str],
        sudo: bool,
        stdin: str | bytes = "",
        end_on_node: bool = False,
    ) -> SSHResult:
        r = super().run(_deadline, n, cmd, sudo, stdin, end_on_node)
        done = Completed(r.rc, r.raw_stdout, (NOISE + r.stderr).encode(), r.duration, False)
        client = ssh.Client()
        with mock.patch.object(client, "_ensure_master"), mock.patch.object(ssh, "run_command", return_value=done):
            return client.run(_deadline, n, cmd, sudo, stdin)


def node_cases() -> Iterator[Any]:
    for param in all_cases():
        if "exec" in param.values[2].answers:
            yield param


@pytest.mark.parametrize(("name", "what", "case"), list(node_cases()))
def test_the_case_with_noise_lines(name: str, what: str, case: Case, url: str) -> None:
    """The lines of ssh and sudo in the stderr do not change the answer, and do not hide a failure."""
    check_case(name, what, case, url, NoisySSH)


def check_case(name: str, what: str, case: Case, url: str, ssh_class: type[FakeSSH]) -> None:
    """Make the call of the case against the fakes, and check its result or its exception."""
    fake = Fake()
    fake.answers["node_list"] = lambda **_: NODES
    for method, value in case.answers.items():
        fake.answers[method] = value if callable(value) else (lambda v=value, **_: v)
    env = Env(fake_platform(fake, Limits(read_only=True) if what == "refused" else None, ssh_class), url)
    if inspect.isclass(case.expect) and issubclass(case.expect, BaseException):
        with pytest.raises(Error) as caught:
            consume(case.call(env))
        assert isinstance(caught.value, case.expect), f"{name}: {caught.value!r}"
        if isinstance(caught.value, WaitTimeout):  # C9: the last state that the call saw
            assert caught.value.result.state is not None, f"{name}: a WaitTimeout with no state"
        assert documented(name, type(caught.value)), f"{name}: its Raises: does not name {type(caught.value).__name__}"
        if what == "refused":
            assert [m for m, _ in fake.calls if m != "node_list"] == [], f"{name}: a refused call sends {fake.calls}"
            assert str(caught.value).endswith(": the limits refuse it (read_only)"), str(caught.value)
        return
    result = consume(case.call(env))
    if case.expect is not RETURNS:
        assert result == case.expect
    if what == "unchecked" and name not in CHECK_FALSE_VALUE:
        assert isinstance(result, (Result, WaitResult)), f"{name}(check=False) gives {result!r}"
        assert result.ok is False, f"{name}(check=False): the failure gives {result!r}"
    if what == "missing":
        assert fits(name, result), f"{name}: the return type does not allow {result!r}"


def consume(result: Any) -> Any:
    """The result. A generator runs to its end, so that its errors come now."""
    return list(result) if isinstance(result, (Iterator, LogLines)) else result


def function(name: str) -> Callable[..., Any]:
    return next(fn for n, fn, _ in public_functions() if n == name)


def raises_section(fn: Callable[..., Any]) -> str:
    doc = inspect.getdoc(fn) or ""
    return doc.split("\nRaises:", 1)[1] if "\nRaises:" in doc else ""


def documented(name: str, error: type) -> bool:
    """True if the Raises: section of the method names the class or one of its bases (not Error)."""
    text = raises_section(function(name))
    names = [c.__name__ for c in error.__mro__ if issubclass(c, Error) and c is not Error] or ["Error"]
    return any(re.search(rf"\b{n}\b", text) for n in names)


def fits(name: str, result: Any) -> bool:
    """True if the return annotation of the method allows the empty answer."""
    annotation = str(inspect.signature(function(name)).return_annotation)
    if result is None:
        return "None" in annotation
    if result is False:
        return "bool" in annotation
    return True


def test_raises_names_only_ktest_errors() -> None:
    wrong = []
    for name, fn, _ in public_functions():
        for found in re.findall(r"^\s{4}([A-Z]\w+):", raises_section(fn), re.MULTILINE):
            if found == "TypeError":
                continue  # a wrong type raises TypeError (docs/errors.md)
            cls = getattr(ktest_api, found, None)
            if not (inspect.isclass(cls) and issubclass(cls, Error)):
                wrong.append(f"{name}: {found}")
    assert not wrong, wrong


def test_each_exception_is_in_errors_and_is_an_error() -> None:
    exported = [getattr(ktest_api, n) for n in ktest_api.__all__]
    classes = [c for c in exported if inspect.isclass(c) and issubclass(c, BaseException)]
    assert all(c.__module__ == "ktest_api.errors" and issubclass(c, Error) for c in classes)
    defined = [c for c in vars(errors).values() if inspect.isclass(c) and issubclass(c, BaseException)]
    assert sorted(c.__name__ for c in defined) == sorted(c.__name__ for c in classes)


def test_the_coverage() -> None:
    """Prints the count of the methods: with cases, and static only (with the reason)."""
    run_cases = [n for n, e in CONTRACT.items() if any(getattr(e, c) for c in CASES)]
    static_only = [n for n, e in CONTRACT.items() if e.static and not any(getattr(e, c) for c in CASES)]
    print(f"{len(CONTRACT)} public methods; {len(run_cases)} with cases; {len(static_only)} static only")
    assert len(run_cases) + len(static_only) + sum(1 for e in CONTRACT.values() if e == OTHER) == len(CONTRACT)


# --- C1: None for a collection only where the thing can be missing (R1) -------------------------------------

# The questions about the items of a thing that may not exist: None if the thing does not exist, [] if it has no
# items. Each other question that returns a collection gives [] (or {}) for no items, never None.
ITEMS_OF_A_THING: dict[str, str] = {
    "Device.vfs": "a device that is not a PF has no VFs",
    "Dpkg.files": "a package that is not installed",
    "Node.cni_configs": "a directory /etc/cni/net.d that is not there",
    "NetNS.fdb": "an interface that is not there",
    "NodeJournal.entries": "a boot that is not in the journal",
    "NodeJournal.kernel_problems": "a boot that is not in the journal",
    "Nodes.group": "a group that is not in the inventory",
    "Nodes.others": "a node that is not there",
    "Nodes.group_vars": "a group that is not in the inventory",
    "Kubernetes.log_lines": "a pod or a container that is not there",
    "Cri.log_lines": "a container that is not there",
    "Concourse.builds": "a pipeline or a job that is not there",
    "Concourse.build_log_lines": "a build that is not there",
    "Concourse.build_log_tail": "a build that is not there",
    "Kubernetes.get": "an object that is not there",
    "Limits.path_patterns": "no limit: None is no limit, () allows no path",
    "Interface.features": "the driver does not support the question (R2)",
    "Interface.rings": "the driver does not support the question (R2)",
    "Interface.channels": "the driver does not support the question (R2)",
    "Interface.coalesce": "the driver does not support the question (R2)",
    "Interface.pause": "the driver does not support the question (R2)",
    "Interface.module": "the driver does not support the question (R2)",
}


def returns_none_and_a_collection(fn: Callable[..., Any]) -> bool:
    """Tells if the return type of a function is a union of None and a collection: a list, a tuple, a dict, a
    mapping, a class that is a list or a dict (Items, NodeGroup), LogLines or a Journal. Raises nothing."""
    module = inspect.getmodule(fn)
    names = {**vars(ktest_api), **(vars(module) if module else {})}
    hint = typing.get_type_hints(fn, globalns=names).get("return")
    if typing.get_origin(hint) not in (typing.Union, types.UnionType) or type(None) not in typing.get_args(hint):
        return False
    for arg in typing.get_args(hint):
        origin = typing.get_origin(arg) or arg
        if inspect.isclass(origin) and issubclass(origin, (list, tuple, dict, Mapping, LogLines, Journal)):
            return True
    return False


def test_none_for_a_collection_only_where_the_thing_can_be_missing() -> None:
    found = {name for name, fn, _ in public_functions() if returns_none_and_a_collection(fn)}
    assert sorted(found - set(ITEMS_OF_A_THING)) == [], "a collection gives [] for no items, not None (R1)"
    assert sorted(set(ITEMS_OF_A_THING) - found) == [], "ITEMS_OF_A_THING has a name that does not return None"


# --- C2: output of a wrong form gives JSONError, never an empty answer --------------------------------------

# The answers of a wrong form. Each node command (exit code 0), each Kubernetes request and each HTTP request of
# the question gets one of them. The real parsers run: the SSH client, the Kubernetes client and the HTTP
# clients of ktest-api.
GARBAGE = ("", "garbage\n", "{}", "[]", '{"x": 1}', '[{"x": 1}]')

# The answers whose empty result is a real answer, and why: "Class.method" and the garbage texts.
IP_JSON = ("ip -j and bridge -j print [] or nothing for no items (Result.json_list)", ("", "[]"))
NO_TIME = "a line with no time before the first time is not a line of the container: result.log_lines skips it"
REAL_EMPTY: dict[str, tuple[tuple[str, ...], str]] = {
    "Concourse.builds": (("[]",), "a job with no build"),
    "Cri.log_lines": (GARBAGE, NO_TIME),
    "Kubernetes.log_lines": (GARBAGE, NO_TIME),
    "Cri.logs": (("",), "a container that wrote nothing"),
    "Kubernetes.logs": (("",), "a container that wrote nothing"),
    "Device.interfaces": (("",), "ls of the net directory of a device with no interface prints nothing"),
    "Device.vfs": (("",), "a PF with no interface has no VF"),
    "Node.devices": (("",), "ls of /sys/class/net with no interface prints nothing"),
    "Dpkg.files": (("",), "dpkg-query -L of a package with no files prints no path"),
    "Dpkg.history": (("",), "find prints no file: the node has no apt history"),
    "NetNS.iptables": (
        ("",),
        "the nft backend of iptables-save writes nothing for a table that nftables does not have",
    ),
    "NetNS.sockets": (("",), "ss -H prints nothing when the namespace has no socket"),
    "Node.kernel_cmdline": (("",), "an empty /proc/cmdline: the kernel booted with no parameters"),
    "Node.kernel_modules": (("",), "an empty /proc/modules: the kernel has no loaded module"),
    "NodeJournal.boots": (("",), "journalctl prints nothing when the journal has no boot"),
    "NodeJournal.entries": (("",), "journalctl prints nothing when no entry matches"),
    "NodeJournal.kernel_problems": (("",), "journalctl prints nothing when no entry matches"),
    **{
        f"NetNS.{q}": (IP_JSON[1], IP_JSON[0])
        for q in ("address_of", "fdb", "interface", "interfaces", "neighbors", "route_rules", "routes")
    },
}

# The kinds that the discovery answer of the Kubernetes client has, with their scope.
K8S_KINDS = {
    "Pod": True,
    "Node": False,
    "Event": True,
    "Namespace": False,
    "Service": True,
    "EndpointSlice": True,
    "Deployment": True,
    "DaemonSet": True,
    "StatefulSet": True,
    "CustomResourceDefinition": False,
}
DISCOVERY = json.dumps(
    {"resources": [{"name": k.lower() + "s", "kind": k, "namespaced": n} for k, n in K8S_KINDS.items()]}
).encode()


def is_empty(value: Any) -> bool:
    """Tells if a value is an empty answer: None, "", 0, False, an empty collection, or a typed object whose
    fields (not raw) are all empty. Raises nothing."""
    if value is None or value is False or (isinstance(value, (int, float)) and value == 0):
        return True
    if isinstance(value, (str, bytes, list, tuple, dict)):
        return len(value) == 0
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        fields = [getattr(value, f.name) for f in dataclasses.fields(value) if f.name != "raw"]
        return all(is_empty(f) for f in fields)
    return False


class GarbageExec(Exec):
    """The answer of the fake SSH client: the successful answers of the case table, and the garbage for each
    other command."""

    def __init__(self, table: Mapping[str, Result | Exception], text: str) -> None:
        super().__init__({k: v for k, v in table.items() if isinstance(v, Result) and v.rc == 0})
        self.text = text

    @override
    def __call__(self, cmd: str | list[str], **_: object) -> Result:
        line = shlex.join(cmd) if isinstance(cmd, list) else cmd
        found = next((v for k, v in self.table.items() if k in line), None)
        return found if isinstance(found, Result) else Result(0, self.text, "", 0.0)


class GarbageSSH(FakeSSH):
    """The fake SSH client with the real boot_id(): it reads the boot ID with a node command."""

    @override
    def boot_id(self, _deadline: Deadline, n: Any) -> str:
        return ssh.Client.boot_id(self, _deadline, n)  # ty: ignore[invalid-argument-type]


def kube_send(text: str) -> Callable[..., tuple[int, bytes]]:
    """The replacement of the transport of the Kubernetes client: the discovery answer for a discovery path,
    the garbage for each other request. Raises nothing."""
    return lambda _client, _deadline, _method, path, *_a, **_k: (
        200,
        DISCOVERY if path.startswith(("/api/", "/apis/")) and path.count("/") <= 3 else text.encode(),
    )


class GarbageHTTP(http.server.BaseHTTPRequestHandler):
    """An HTTP server that answers each request with the text of the server: a Concourse token for the token
    path."""

    def do_GET(self) -> None:
        self.answer()

    def do_POST(self) -> None:
        self.answer()

    def answer(self) -> None:
        assert isinstance(self.server, GarbageServer)
        body = '{"access_token": "t"}' if self.path.endswith("/sky/issuer/token") else self.server.text
        data = body.encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    @override
    def log_message(self, format: str, *args: Any) -> None:
        pass


class GarbageServer(http.server.ThreadingHTTPServer):
    text = ""


@pytest.fixture(scope="module", name="garbage_server")
def fixture_garbage_server() -> Iterator[GarbageServer]:
    server = GarbageServer(("127.0.0.1", 0), GarbageHTTP)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture(scope="module", name="kubeconfig")
def fixture_kubeconfig(tmp_path_factory: pytest.TempPathFactory) -> str:
    path = tmp_path_factory.mktemp("kube") / "kubeconfig"
    cluster = {"server": "http://127.0.0.1:1"}
    user = {"token": "x"}
    context = {"cluster": "fake", "user": "fake"}
    path.write_text(
        json.dumps(
            {
                "apiVersion": "v1",
                "kind": "Config",
                "current-context": "fake",
                "clusters": [{"name": "fake", "cluster": cluster}],
                "users": [{"name": "fake", "user": user}],
                "contexts": [{"name": "fake", "context": context}],
            }
        )
    )
    return str(path)


# The questions with no failure case in CONTRACT: the call that gets the garbage.
GARBAGE_CALLS: dict[str, Case] = {
    "Ansible.inventory": Case(lambda e: Ansible("/nonexistent/hosts.yaml").inventory()),
    "Ansible.group_vars": Case(lambda e: Ansible("/nonexistent/hosts.yaml").group_vars()),
}

# The questions that read no source, and why: they get no garbage.
NO_SOURCE: dict[str, str] = {
    "KernelCmdline.get": "reads the parameters in memory",
    "KernelCmdline.has": "reads the parameters in memory",
    "Device.mlx": "runs nothing: the driver of the device in memory tells it",
    "Nodes.get": "reads the nodes of the site in memory",
    "Nodes.others": "reads the nodes of the site in memory",
    "Platform.node": "reads the nodes of the site in memory",
    "Limits.path_patterns": "reads the limits in memory",
    "Limits.path_refusal": "reads the limits in memory",
    "Node.reachable": "the answer is the exit code of ssh: the output does not count",
}


def garbage_cases() -> Iterator[Any]:
    """A pytest param for each garbage answer of each question of CONTRACT that reads a source: the call of its
    failure case, or of GARBAGE_CALLS. Raises nothing."""
    for name, entry in CONTRACT.items():
        case = entry.failure or GARBAGE_CALLS.get(name)
        if entry.kind == "question" and case is not None:
            for text in GARBAGE:
                yield pytest.param(name, text, case, id=f"{name}-{text!r}")


def test_each_question_that_reads_a_source_gets_the_garbage() -> None:
    covered = {p.values[0] for p in garbage_cases()}
    questions = {n for n, e in CONTRACT.items() if e.kind == "question"}
    assert sorted(questions - covered - set(NO_SOURCE)) == [], "add a call to GARBAGE_CALLS, or a reason to NO_SOURCE"
    assert sorted(set(NO_SOURCE) & covered) == [], "NO_SOURCE has a question that gets the garbage"


@pytest.mark.parametrize(("name", "text", "case"), list(garbage_cases()))
def test_garbage_gives_json_error(
    name: str, text: str, case: Case, garbage_server: GarbageServer, kubeconfig: str
) -> None:
    fake = Fake()
    fake.answers["node_list"] = lambda **_: NODES
    table = case.answers.get("exec")
    fake.answers["exec"] = GarbageExec(table.table if isinstance(table, Exec) else {}, text)
    p = fake_platform(fake, ssh=GarbageSSH)
    p.k8s = Kubernetes(kubeconfig)
    p.wait = Wait(p.k8s)
    p.nodes._ansible = Ansible("/nonexistent/hosts.yaml")  # noqa: SLF001  # the real parser of ansible-inventory
    garbage_server.text = text
    env = Env(p, f"127.0.0.1:{garbage_server.server_address[1]}")
    texts, reason = REAL_EMPTY.get(name, ((), ""))
    inventory_output = Completed(0, text.encode(), b"", 0.0, False)
    with (
        mock.patch.object(kube.Client, "_send", kube_send(text)),
        mock.patch("ktest_api._inventory.run_command", return_value=inventory_output),
    ):
        try:
            result = consume(case.call(env))
        except (JSONError, RegistryError, DebError):
            return
        except Exception as e:  # noqa: BLE001  # the test reports each other exception
            pytest.fail(f"{name} with {text!r}: {type(e).__name__}: {e}")
    assert not is_empty(result) or (text in texts and reason), f"{name} with {text!r} gives the empty answer {result!r}"


# --- C3: a failed command with no message, and a missing tool, raise CommandFailed --------------------------

# The (method, variant) pairs whose answer to a failed command is documented, and why. variant is "rc1" (exit
# code 1, an empty stderr) or "rc127" (exit code 127, the stderr of the case).
DPKG_EXIT = "dpkg-query exits with 1 for no package or no path (dpkg-query(1)): the exit code tells it"
GREP_EXIT = "grep -H ^ exits with 1 when no file has a line (grep(1)): each file is empty"
DOCUMENTED_EXIT: dict[str, str] = {
    **{f"Dpkg.{q}:rc1": DPKG_EXIT for q in ("files", "package", "package_of", "packages")},
    "Node.sysctl:rc1": GREP_EXIT,
    "NodeJournal.kernel_problems:rc1": (
        "kernel_problems searches with journalctl --grep, which exits 1 with no output and no stderr if nothing "
        "matches (systemd 257): an empty Journal"
    ),
    "Node.conntrack:rc1": GREP_EXIT + ", and an empty count raises JSONError",
    "Mlx.config:rc1": "mstconfig writes its errors to the stdout: the stdout of the case tells the unknown setting",
}


def with_answer(case: Case, replace: Callable[[Result], Result]) -> Case | None:
    """The case with each failed node command answered by replace(result). None if the case has no failed node
    command. Raises nothing."""
    table = case.answers.get("exec")
    if not isinstance(table, Exec):
        return None
    if not any(isinstance(v, Result) and v.rc != 0 for v in table.table.values()):
        return None
    new = {k: replace(v) if isinstance(v, Result) and v.rc != 0 else v for k, v in table.table.items()}
    return Case(case.call, {**case.answers, "exec": Exec(new)}, case.expect)


def exit_cases() -> Iterator[Any]:
    """A pytest param for each question of CONTRACT with a failed node command in a missing, gone or failure
    case: the command fails with exit code 1 and an empty stderr, or with exit code 127. Raises nothing."""
    variants: dict[str, Callable[[Result], Result]] = {
        "rc1": lambda r: Result(1, r.stdout, "", 0.0),
        "rc127": lambda r: Result(127, r.stdout, r.stderr or "sh: 1: tool: not found", 0.0),
    }
    for name, entry in CONTRACT.items():
        if entry.kind != "question":
            continue
        for what in ("missing", "gone", "failure"):
            source = getattr(entry, what)
            for variant, replace in variants.items():
                case = with_answer(source, replace) if source is not None else None
                if case is not None:
                    yield pytest.param(name, variant, case, id=f"{name}-{what}-{variant}")


def node_questions() -> list[str]:
    """The questions of CONTRACT whose first call that goes out is a node command. Raises nothing."""
    return [n for n, e in CONTRACT.items() if e.kind == "question" and first_call(n) == "exec"]


def first_call(name: str) -> str:
    """The first call of a method that goes out ("exec", "k8s_get", ...), or "" if none. Raises nothing."""
    try:
        done = public_calls.attempt(name, {})
    except (KeyError, StopIteration):
        return ""
    return done.calls[0][0] if done.calls else ""


# The node questions with no failed node command in CONTRACT, and why.
NO_EXIT_CASE: dict[str, str] = {
    "Node.reachable": "a failed command is the answer False: the question asks if a command can run",
}


def test_each_node_question_gets_the_exit_codes() -> None:
    covered = {p.values[0] for p in exit_cases()}
    missing = sorted(set(node_questions()) - covered - set(NO_EXIT_CASE))
    assert missing == [], f"add a failure case with a failed node command to CONTRACT: {missing}"


@pytest.mark.parametrize(("name", "variant", "case"), list(exit_cases()))
def test_a_failed_command_tells_nothing(name: str, variant: str, case: Case, url: str) -> None:
    if f"{name}:{variant}" in DOCUMENTED_EXIT:
        return
    fake = Fake()
    fake.answers["node_list"] = lambda **_: NODES
    for method, value in case.answers.items():
        fake.answers[method] = value if callable(value) else (lambda v=value, **_: v)
    env = Env(fake_platform(fake), url)
    with pytest.raises(Error) as caught:
        consume(case.call(env))
    assert isinstance(caught.value, (CommandFailed, NotFound)), f"{name} {variant}: {caught.value!r}"


# --- C3: one module reads the text of a failed command ---------------------------------------------------

SRC = pathlib.Path(ktest_api.__file__).parent
TEXT_METHODS = frozenset({"startswith", "endswith", "lower", "upper", "casefold", "find", "index", "count"})
MATCH_METHODS = frozenset({"search", "match", "fullmatch", "findall", "finditer"})

# The functions outside _stderr.py that read a stderr text, and why. They tell no answer.
STDERR_READERS: dict[str, str] = {
    "_ssh.remove_noise": "removes the lines of ssh and sudo from each stderr (docs/errors.md): it tells no answer",
}


def mentions_stderr(node: ast.AST) -> bool:
    """Tells if an expression reads a stderr: a name or an attribute with "stderr" in it. The module _stderr is
    not a stderr. Raises nothing."""
    for part in ast.walk(node):
        if isinstance(part, ast.Name) and "stderr" in part.id and part.id != "_stderr":
            return True
        if isinstance(part, ast.Attribute) and "stderr" in part.attr:
            return True
    return False


def stderr_tests(tree: ast.AST) -> Iterator[ast.AST]:
    """The text tests of a stderr in a module: `in`, a str method (startswith, lower, ...) or a regexp match.
    Raises nothing."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Compare) and any(isinstance(op, (ast.In, ast.NotIn)) for op in node.ops):
            if any(mentions_stderr(n) for n in (node.left, *node.comparators)):
                yield node
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            attr = node.func.attr
            if attr in TEXT_METHODS and mentions_stderr(node.func.value):
                yield node
            if attr in MATCH_METHODS and any(mentions_stderr(a) for a in node.args):
                yield node


def function_at(tree: ast.Module, line: int) -> str:
    """The name of the function or the method at a line of a module ("" at the top level). Raises nothing."""
    found = ""
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.lineno <= line <= (node.end_lineno or 0):
            found = node.name
    return found


def test_only_the_stderr_module_reads_the_text_of_a_failed_command() -> None:
    found = []
    for path in sorted(SRC.glob("*.py")):
        if path.name == "_stderr.py":
            continue
        tree = ast.parse(path.read_text())
        for node in stderr_tests(tree):
            where = f"{path.stem}.{function_at(tree, getattr(node, 'lineno', 0))}"
            if where not in STDERR_READERS:
                found.append(f"{path.name}:{getattr(node, 'lineno', 0)} ({where})")
    assert not found, f"put the test of the stderr text in ktest_api._stderr: {found}"


# --- C7: one sudo default for each kind of data (docs/commands.md) ------------------------------------------

COMMANDS_DOC = (pathlib.Path(__file__).parent.parent / "docs" / "commands.md").read_text()

# The kind of data of each method with a sudo parameter. Each method of one kind has one default.
SUDO_DATA: dict[str, str] = {
    "Node.run": "a command of the caller",
    "NetNS.run": "a command of the caller",
    "Node.file": "a file of the node",
    "Node.cni_configs": "the CNI configuration: containerd and kind make /etc/cni/net.d with the mode 0700",
    "Node.has_file": "a file of the node",
    "Node.real_path": "a file of the node",
    "Node.certificate": "a file of the node",
    "Systemd.boot_timeline": "a file of the node",
    "NodeJournal.entries": "the journal",
    "NodeJournal.boots": "the journal",
    "NodeJournal.kernel_problems": "the journal",
}

# The first word of a method in docs/commands.md, and its class.
DOC_OBJECTS = {
    "node.systemd": "Systemd",
    "node.journal": "NodeJournal",
    "node.dpkg": "Dpkg",
    "node.cri": "Cri",
    "node": "Node",
    "netns": "NetNS",
    "Interface": "Interface",
    "Mlx": "Mlx",
}


def doc_names(text: str) -> list[str]:
    """The public names of the methods in a text of docs/commands.md, for example "Systemd.unit" for
    `node.systemd.unit()`. A list such as "`node.journal.entries()`, `boots()`" gives each method. Raises
    nothing."""
    found = []
    last = ""
    for call in re.findall(r"`([\w.]+)\(\)`", text):
        obj, _, method = call.rpartition(".")
        last = DOC_OBJECTS.get(obj, last) if obj else last
        found.append(f"{last}.{method}")
    return found


def doc_section(title: str) -> str:
    """The text of a section of docs/commands.md, from its title to the next title. Raises nothing."""
    return COMMANDS_DOC.split(title, 1)[1].split("\n#", 1)[0]


def sudo_calls(name: str) -> list[bool]:
    """The sudo flag of each node command of a method, with an empty answer for each command. Raises
    nothing."""
    done = public_calls.attempt(name, {}, stop=False)
    return [bool(c.get("sudo")) for m, c in done.calls if m == "exec"]


def test_one_sudo_default_for_each_kind_of_data() -> None:
    defaults = {
        name: inspect.signature(fn).parameters["sudo"].default
        for name, fn, _ in public_functions()
        if "sudo" in inspect.signature(fn).parameters
    }
    assert sorted(defaults) == sorted(SUDO_DATA), "give each method with a sudo parameter a kind of data"
    for kind in set(SUDO_DATA.values()):
        found = {defaults[n] for n, k in SUDO_DATA.items() if k == kind}
        assert len(found) == 1, f"{kind}: more than one sudo default: {found}"


def test_the_sudo_table_of_the_docs_has_each_default() -> None:
    table = doc_section("### Questions with a sudo parameter")
    rows = [line for line in table.splitlines() if line.startswith("| `")]
    in_docs = {n: "`sudo=True`" in row.split("|")[2] for row in rows for n in doc_names(row.split("|")[1])}
    for name, fn, _ in public_functions():
        if name in in_docs:
            assert inspect.signature(fn).parameters["sudo"].default is in_docs[name], name
    questions = {n for n in SUDO_DATA if CONTRACT[n].kind == "question"}
    assert sorted(questions - set(in_docs)) == [], "add the question to the sudo table of docs/commands.md"


def fixed_sudo_questions() -> list[str]:
    """The questions with a fixed sudo in docs/commands.md: the listed ones, and each question of node.cri.
    Raises nothing."""
    listed = doc_names(doc_section("### Questions with a fixed sudo"))
    cri = [n for n, e in CONTRACT.items() if n.startswith("Cri.") and e.kind == "question"]
    return sorted({n for n in listed if not n.startswith("Cri.")} | set(cri))


@pytest.mark.parametrize("name", fixed_sudo_questions())
def test_a_question_with_a_fixed_sudo_uses_sudo(name: str) -> None:
    assert "sudo" not in inspect.signature(public_calls.function(name)).parameters
    found = sudo_calls(name)
    # The first command reads the data. A Cri question then reads the clock of the node as the SSH user.
    assert found and found[0], f"{name}: the sudo flags of its commands: {found}"


@pytest.mark.parametrize("name", doc_names(doc_section("### Questions that read as the SSH user")))
def test_a_question_that_reads_as_the_ssh_user_uses_no_sudo(name: str) -> None:
    found = sudo_calls(name)
    assert found and not any(found), f"{name}: the sudo flags of its commands: {found}"


# --- C9: each WaitTimeout and each failed WaitResult tells the last state ------------------------------------


def is_none(node: ast.AST | None, nones: set[str]) -> bool:
    """Tells if an expression is missing, the constant None, or a name that its function sets to None. Raises
    nothing."""
    if node is None or (isinstance(node, ast.Constant) and node.value is None):
        return True
    return isinstance(node, ast.Name) and node.id in nones


def none_names(fn: ast.AST) -> set[str]:
    """The names that a function sets to the constant None. Raises nothing."""
    return {
        t.id
        for n in ast.walk(fn)
        if isinstance(n, ast.Assign) and isinstance(n.value, ast.Constant) and n.value.value is None
        for t in n.targets
        if isinstance(t, ast.Name)
    }


def wait_results(tree: ast.AST) -> Iterator[ast.Call]:
    """The calls WaitResult(...) of a module whose ok is not True and whose state can be None: missing, the
    constant None, or a name that the function sets to None. Raises nothing."""
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        nones = none_names(fn)
        for node in ast.walk(fn):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "WaitResult":
                given = {k.arg: k.value for k in node.keywords} | dict(zip(("ok", "elapsed", "state"), node.args))
                done = given.get("ok")
                if isinstance(done, ast.Constant) and done.value is True:
                    continue
                if is_none(given.get("state"), nones):
                    yield node


def test_each_failed_wait_result_has_a_state() -> None:
    found = []
    for path in sorted(SRC.glob("*.py")):
        tree = ast.parse(path.read_text())
        found += [f"{path.name}:{node.lineno}" for node in wait_results(tree)]
    assert found == [], f"give the WaitResult of a failure the last state that the call saw: {found}"
