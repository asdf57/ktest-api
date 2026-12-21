"""The contract of each public function and method: a question gives None, [] or False for "not there",
and raises for each other failure; an action raises NotFound for a missing object, unless
ignore_not_found=True; each failure is a ktest_api.Error subclass that the docstring names.

CONTRACT has an entry for each public function and method (test_docs.public_functions). A new method
without an entry fails test_the_table_lists_each_public_method. An entry runs its cases against the
fake clients of _fake.py, and a local HTTP server for the clients of other systems. A case that
cannot run against the fakes is static: the entry tells why."""

import hashlib
import http.server
import inspect
import json
import re
import shlex
import threading
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, override
from unittest import mock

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
    JSONError,
    KubeNotFound,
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
    WaitTimeout,
    errors,
    shields,
)
from ktest_api import _ssh as ssh
from ktest_api._inventory import Node as SiteNode
from ktest_api._proc import Completed, Deadline
from ktest_api._ssh import Result as SSHResult
from ktest_api.ansible import Ansible, InventoryEntry
from ktest_api.concourse import Build, Concourse, LogLines
from ktest_api.deb import Package, Repository
from ktest_api.device import Device, Mlx
from ktest_api.kubernetes import Event, Health, K8sNode, KubeletConfig, NodeUsage, ServiceEndpoints, Workload
from ktest_api.net import NetNS, NftRuleset, TcState
from ktest_api.node import parse_cmdline
from ktest_api.osb import Osb
from ktest_api.registry import Image
from ktest_api.result import Handle
from ktest_api.shields import Shields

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
NO_IPV4 = json.dumps([{"ifname": "lo", "mtu": 65536, "addr_info": []}])
HEAD = ok("b1\n10.0 20.0\ncpu 1 2 3\nbtime 1000\n")
POD = Pod.from_raw({"metadata": {"name": "a", "namespace": "n", "uid": "u"}, "spec": {"nodeName": "w1"}})
LOST_POD = Pod.from_raw({"metadata": {"name": "a", "namespace": "n", "uid": "u"}, "spec": {"nodeName": "gone"}})
PENDING = {"metadata": {"name": "a", "namespace": "n"}, "status": {"phase": "Pending"}}
NODES = [SiteNode("w1", "10.0.0.3", in_cluster=True)]
NO_PATH = {
    "stat -L": fails("stat: cannot statx: No such file or directory")
}  # a sysfs path that is not there: the device or the interface is gone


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


def stats_with(result: Result) -> dict[str, Any]:
    return run({"ip -j -d addr": ok(IP_ADDR), "ip -j -s": result})


def device(env: Env, role: Literal["pf", "vf", "device"], bus: str = "pci") -> Device:
    return Device(node=w1(env), address="0000:3b:00.0", bus=bus, driver="mlx5_core", role=role, numa_node=None)


def timeline_parts(timeline: Any) -> tuple[Any, Any, Any]:
    return timeline.units, timeline.files, timeline.processes


def pod_netns(env: Env) -> NetNS:
    return NetNS(w1(env), POD)


def tc_state(env: Env) -> TcState:
    return TcState(w1(env).netns, "eth0", [], {"ingress": [], "egress": []})


NO_SANDBOX = run({"crictl pods": ok('{"items": []}'), **CLOCK})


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
    "Shield.from_raw": Entry(
        "other", corrupt=Case(lambda e: shields.Shield.from_raw({"spec": {"protect": "yes"}}), expect=JSONError)
    ),
    "Reference.parse": OTHER,
    "Result.ok": OTHER,
    "Result.lines": OTHER,
    "Result.json": Entry("other", corrupt=Case(lambda e: Result(0, "not json", "", 0.0).json(), expect=JSONError)),
    "Result.json_list": Entry("other", corrupt=Case(lambda e: Result(0, "{}", "", 0.0).json_list(), expect=JSONError)),
    "Probe.via": OTHER,
    "Probe.count": OTHER,
    "Probe.describe": OTHER,
    "NetNS.at": OTHER,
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
    "Shields.expect_controller_running": Entry(
        "other",
        failure=Case(lambda e: Shields(e.p.k8s).expect_controller_running(), {"k8s_list": refused()}, StatusError),
    ),
    "Shields.expect_all_protected": Entry(
        "other", failure=Case(lambda e: Shields(e.p.k8s).expect_all_protected(), {"k8s_list": refused()}, StatusError)
    ),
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
        missing=Case(lambda e: device(e, "vf").vfs(), expect=[]),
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
        missing=Case(lambda e: eth(e).device(), run({"ip -j -d addr": ok(IP_ADDR)}), None),
        gone=Case(lambda e: eth(e).device(), run({"ip -j -d addr": ok(IP_ADDR), **NO_PATH}), NotFound),
        failure=Case(lambda e: eth(e).device(), run({"ip -j -d addr": ok(IP_ADDR), "find": DENIED}), CommandFailed),
    ),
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
        missing=Case(lambda e: e.p.nodes.group("nosuch"), inventory({}), []),
        failure=Case(
            lambda e: e.p.nodes.group("a"), inventory(raising(ktest_api.AnsibleError("x"))), ktest_api.AnsibleError
        ),
    ),
    "Nodes.get": Entry("question", missing=Case(lambda e: e.p.nodes.get("nosuch"), expect=None)),
    "Nodes.others": Entry(
        "question",
        bad=Case(lambda e: e.p.nodes.others("nosuch"), expect=InvalidValue),
        static="the name of the node is a value of the caller: an unknown name is InvalidValue",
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
    "Shields.shields": Entry(
        "question",
        missing=Case(lambda e: Shields(e.p.k8s).shields(), expect=[]),
        failure=Case(lambda e: Shields(e.p.k8s).shields(), {"k8s_list": refused()}, StatusError),
    ),
    "Shields.pods": Entry(
        "question",
        missing=Case(lambda e: Shields(e.p.k8s).pods(), expect=[]),
        failure=Case(lambda e: Shields(e.p.k8s).pods(), {"k8s_list": refused()}, StatusError),
    ),
    "Shields.installed": Entry(
        "question",
        missing=Case(lambda e: Shields(e.p.k8s).installed(), expect=False),
        failure=Case(lambda e: Shields(e.p.k8s).installed(), {"k8s_get": refused()}, StatusError),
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
            ("uncordon", lambda e: e.p.k8s.uncordon("w1"), lambda e: e.p.k8s.uncordon("w1", ignore_not_found=True)),
        )
    },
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
        unchecked=Case(lambda e: e.p.wait.node_ready("w1", timeout=0.05, check=False).ok, expect=False),
    ),
    "Wait.pods_settled": Entry(
        "action",
        static="a wait has no object to miss: it waits until the state comes",
        failure=Case(
            lambda e: e.p.wait.pods_settled("w1", timeout=0.05, interval=0.01), {"k8s_list": [PENDING]}, WaitTimeout
        ),
        unchecked=Case(
            lambda e: e.p.wait.pods_settled("w1", timeout=0.05, interval=0.01, check=False).ok,
            {"k8s_list": [PENDING]},
            False,
        ),
    ),
    "Wait.pods_ready": Entry(
        "action",
        static="a wait has no object to miss: it waits until the state comes",
        failure=Case(
            lambda e: e.p.wait.pods_ready("n", timeout=0.05, interval=0.01), {"k8s_list": [PENDING]}, WaitTimeout
        ),
        unchecked=Case(
            lambda e: e.p.wait.pods_ready("n", timeout=0.05, interval=0.01, check=False).ok,
            {"k8s_list": [PENDING]},
            False,
        ),
        bad=Case(lambda e: e.p.wait.pods_ready("n", min_count=-1), expect=InvalidValue),
    ),
    "Wait.new_boot": Entry(
        "action",
        static="a wait has no object to miss: it waits until the state comes",
        failure=Case(lambda e: e.p.wait.new_boot("w1", "b1", timeout=0.05, interval=0.01), expect=WaitTimeout),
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
        unchecked=Case(lambda e: w1(e).run("false", check=False).rc, run({"false": fails("")}), 1),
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
        missing=Case(lambda e: w1(e).processes("^nosuch$"), expect=[]),
        failure=Case(lambda e: w1(e).processes("x"), run({"ps -eo": DENIED}), CommandFailed),
        corrupt=Case(lambda e: w1(e).processes("x"), run({"ps -eo": ok("x y\n")}), JSONError),
        bad=Case(lambda e: w1(e).processes("("), expect=InvalidValue),
    ),
    "Node.filesystems": Entry(
        "question",
        missing=Case(lambda e: w1(e).filesystems(), run({"df": ok("header\n")}), []),
        failure=Case(lambda e: w1(e).filesystems(), run({"df": DENIED}), CommandFailed),
        corrupt=Case(lambda e: w1(e).filesystems(), run({"df": ok("header\nx y\n")}), JSONError),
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
        missing=Case(lambda e: w1(e).journal.entries().entries, run({"journalctl": fails("-- No entries --")}), []),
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
            lambda e: w1(e).journal.kernel_problems().entries, run({"journalctl": fails("-- No entries --")}), []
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
    "Systemd.unit_timeline": Entry(
        "question",
        missing=Case(lambda e: w1(e).systemd.unit_timeline(), expect=[]),
        failure=Case(lambda e: w1(e).systemd.unit_timeline(), run({"list-units": DENIED}), CommandFailed),
    ),
    # Network namespaces
    "NetNS.run": Entry(
        "action",
        gone=Case(lambda e: pod_netns(e).run(["true"]), NO_SANDBOX, NotFound),
        failure=Case(lambda e: w1(e).netns.run(["false"]), run({"false": fails("")}), CommandFailed),
        unchecked=Case(lambda e: w1(e).netns.run(["false"], check=False).rc, run({"false": fails("")}), 1),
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
    ),
    "NetNS.address_of": Entry(
        "question",
        missing=Case(lambda e: w1(e).netns.address_of("lo"), run({"ip -j": ok(NO_IPV4)}), None),
        failure=Case(lambda e: w1(e).netns.address_of(), run({"ip -j": DENIED}), CommandFailed),
    ),
    "NetNS.tc": Entry(
        "question",
        missing=Case(lambda e: w1(e).netns.tc("nosuch"), run({"tc -j": fails('Cannot find device "nosuch"')}), None),
        failure=Case(lambda e: w1(e).netns.tc("eth0"), run({"tc -j": DENIED}), CommandFailed),
        corrupt=Case(lambda e: w1(e).netns.tc("eth0"), run({"tc -j": ok("not json")}), JSONError),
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
            lambda e: w1(e).cri.exec("c1", ["false"], check=False).rc,
            run({"crictl": fails("command terminated with exit code 1")}),
            1,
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


# --- the tests -------------------------------------------------------------------------------------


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
        assert documented(name, type(caught.value)), f"{name}: its Raises: does not name {type(caught.value).__name__}"
        if what == "refused":
            assert [m for m, _ in fake.calls if m != "node_list"] == [], f"{name}: a refused call sends {fake.calls}"
            assert str(caught.value).endswith(": the limits refuse it (read_only)"), str(caught.value)
        return
    result = consume(case.call(env))
    if case.expect is not RETURNS:
        assert result == case.expect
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
