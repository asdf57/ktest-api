"""The table of bad inputs for the structured str parameters of ktest-api. tests/test_input_table.py runs it
against the fake engine (tests/_fake.py).

ktest-api is the enforcement boundary for input values. This table covers each public method of the library,
not only the methods that a consumer (ktest-mcp) gives as tools.

A Target is one parameter of one method: the class, the method, the parameter, a valid value and a call. The
generators make one Case for each target and each attack:
- "nul", "surrogate": a NUL character or a lone surrogate in the valid value.
- "ctl-XX": each other ASCII control character in the valid value.
- "dash", "dash-dash": a leading "-" or "--".
- "traversal-*": "/../", "//" or "/./" in the valid value, and ".." alone.
- "glob-*": "*", "?", "[" or "]" in the valid value.
- "long-*": very long values.
- "type-*": a value of a wrong type: a list, a dict, an int or None for a str, and the reverse for a list.

A free-form target (the command of Node.run, the manifest of Kubernetes.apply, a patch body) gets only the
"nul" and "surrogate" cases. ktest-api sends these as the caller gives them (AGENTS.md section 1a).

Each case has one of two safe outcomes. The runner tells which (outcome()):
- The call raises InvalidValue or Refused (TypeError for a wrong type) before a command or a request.
- The commands and the requests have the same form as for the valid value: the value is one literal
  argument, never a separate option, and never a path that escapes the checked path.

BUGS lists the known bugs. The runner expects their cases to fail (strict xfail)."""

import dataclasses
import fnmatch
import hashlib
import inspect
import io
import re
import shlex
import tarfile
import typing
import urllib.parse
from collections.abc import Callable
from typing import Any, Literal
from unittest import mock

import httpx
from _fake import Fake, fake_platform

import ktest_api
from ktest_api import (
    Ansible,
    Dpkg,
    InvalidValue,
    Kubernetes,
    Limits,
    NetNS,
    Node,
    NodeJournal,
    Nodes,
    Platform,
    Refused,
    Result,
    Systemd,
    Wait,
)
from ktest_api import _kube as kube
from ktest_api import _ssh as ssh
from ktest_api._inventory import Node as SiteNode
from ktest_api._proc import Deadline
from ktest_api.concourse import Concourse
from ktest_api.cri import Cri
from ktest_api.deb import Package, Repository
from ktest_api.device import Mlx
from ktest_api.net import Probe
from ktest_api.registry import Image
from ktest_api.shields import Shields

# How a target puts the value into its argument: as it is, as the item of a list, as the key or as the
# value of a dict.
Shape = Literal["str", "list", "key", "value"]
Call = Callable[[Any, Any], object]  # (Env, the argument) -> the result of the call

# The file limits of the node of Env.limited: the paths that a path target may reach with limits.
LIMITED_PATHS = ("/etc/kubernetes/*", "/var/log/pods/*", "/proc/sys/net/*")

# The calls of the fake that read: a read method of Kubernetes records only these.
K8S_READS = frozenset({"k8s_get", "k8s_list", "k8s_logs", "k8s_node_proxy", "k8s_health", "k8s_version"})

# The keywords of iproute2 that take the next argument as a name: "dev <ifname>", "oif <ifname>".
IP_KEYWORDS = frozenset({"dev", "oif"})


@dataclasses.dataclass(frozen=True)
class Target:
    """One structured parameter of one public method, with a valid value and a call."""

    cls: type
    method: str
    param: str
    base: str  # a valid value. The attacks change it.
    call: Call  # calls the method with the argument
    shape: Shape = "str"
    prefix: str = ""  # comes before each value, also before an attack: "{tmp}/" keeps a local path in tmp
    limited: bool = False  # the call uses a node with file limits (Env.limited)
    free_form: bool = False  # the caller gives any text: only the NUL and surrogate cases
    sends: bool = True  # the valid call sends at least one command or request
    variant: str = ""  # tells two targets of one parameter apart, for example "key" and "value"

    @property
    def name(self) -> str:
        """The name of the target, for example "Node.file.path" or "Node.file.path[limits]". Raises nothing."""
        where = f"{self.cls.__name__}.{self.method}.{self.param}"
        variant = "limits" if self.limited else self.variant
        return where + (f"[{variant}]" if variant else "")


@dataclasses.dataclass(frozen=True)
class Case:
    """One attack on one target."""

    target: Target
    attack: str  # the class and the attack, for example "traversal-dotdot"
    value: Any  # the attack value, before the shape and the prefix

    @property
    def id(self) -> str:
        """The case ID, for example "Node.file.path:traversal-dotdot". Raises nothing."""
        return f"{self.target.name}:{self.attack}"

    @property
    def is_type(self) -> bool:
        """Tells if the case gives a value of a wrong type. Raises nothing."""
        return self.attack.startswith("type-")


# --- the environment of a case ---


@dataclasses.dataclass
class Env:
    """The objects of one call: the fake platform, its node "w1", a node with file limits, the clients of
    other systems, and a temporary directory. Each command and each request goes into fake.calls."""

    fake: Fake
    platform: Platform
    node: Node
    limited: Node
    concourse: Concourse
    repository: Repository
    package: Package
    image: Image
    ansible: Ansible
    shields: Shields
    tmp: str


def _deb_file() -> bytes:
    """A .deb file with one file, /opt/tool. Raises nothing."""
    data = _tar_bytes({"./opt/tool": b"tool"}, "w:xz")
    control = _tar_bytes({"./control": b"Package: tool\nVersion: 1.0\nArchitecture: amd64\n"}, "w:gz")
    out = b"!<arch>\n"
    for name, body in (("debian-binary", b"2.0\n"), ("control.tar.gz", control), ("data.tar.xz", data)):
        out += f"{name:<16}{0:<12}{0:<6}{0:<6}{100644:<8}{len(body):<10}`\n".encode() + body
        out += b"\n" if len(body) % 2 else b""
    return out


def _tar_bytes(files: dict[str, bytes], mode: Literal["w", "w:gz", "w:xz"]) -> bytes:
    """A tar archive of the files, in the mode. Raises nothing."""
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode=mode) as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(data), 0o644
            tar.addfile(info, io.BytesIO(data))
    return out.getvalue()


DEB = _deb_file()  # the package of Env.package

# The output of `tar -cf -` on the node for Node.pull(): one file "f". Each byte is ASCII, so it can be
# the stdout text of the fake.
PULL_TAR = _tar_bytes({"f": b"x"}, "w").decode("ascii")

# The Release file and the Packages index of the fake apt repository (suite "stable", component "main").
PACKAGES = "Package: tool\nVersion: 1.0\nArchitecture: amd64\nFilename: pool/tool.deb\n"
RELEASE = (
    "SHA256:\n " + hashlib.sha256(PACKAGES.encode()).hexdigest() + f" {len(PACKAGES)} main/binary-amd64/Packages\n"
)


# The answers of the fake node by the start of the command. They let a valid call go on to the command
# that has the value.
NODE_ANSWERS: dict[tuple[str, ...], Result] = {
    ("tar",): Result(0, PULL_TAR, "", 0.0),
    ("grep", "-qF"): Result(1, "", "", 0.0),  # no file is mounted over the path of replace_file()
    ("date",): Result(0, "1765000000.0\n", "", 0.0),
    ("cat", "/proc/uptime"): Result(0, "100.0 50.0\n", "", 0.0),
    ("cat", "/proc/sys/kernel/random/boot_id"): Result(0, "boot-1\n100.0 50.0\nbtime 1765000000\n", "", 0.0),
}


def node_answer(cmd: Any = None, **_: Any) -> Result:
    """The answer of the fake node to a command: realpath gives the path back, NODE_ANSWERS gives the answer
    of a known command. Each other command succeeds with no output. Raises nothing."""
    argv = cmd if isinstance(cmd, list) else []
    if argv[:1] == ["realpath"] and isinstance(argv[-1], str):
        return Result(0, argv[-1] + "\n", "", 0.0)
    if argv[:1] == ["stat"] and str(argv[-1]).endswith(".ktest-orig"):  # no earlier replace_file()
        return Result(1, "", "stat: No such file or directory", 0.0)
    known = (r for start, r in NODE_ANSWERS.items() if tuple(argv[: len(start)]) == start)
    return next(known, Result(0, "", "", 0.0))


class HTTPRecorder:
    """The transport of the fake HTTP servers (Concourse, the apt repository). It records each request in
    the Fake as "http" (method, url) and answers it."""

    def __init__(self, fake: Fake) -> None:
        self.fake = fake

    def __call__(self, request: httpx.Request) -> httpx.Response:
        """Record the request and answer it. Raises nothing."""
        url = request.url
        self.fake.handle("http", verb=request.method, path=url.raw_path.decode("ascii", "replace"))
        path = url.path
        if path.endswith("/sky/issuer/token"):
            return httpx.Response(200, json={"access_token": "t"})
        if path.endswith("/builds"):
            return httpx.Response(200, json=[])
        if path.endswith("/events"):
            return httpx.Response(200, text="event: end\ndata: \n\n")
        if "/builds/" in path:
            return httpx.Response(200, json={"id": 1})
        if path.endswith("/InRelease"):
            return httpx.Response(200, text=RELEASE)
        if path.endswith("/main/binary-amd64/Packages"):
            return httpx.Response(200, text=PACKAGES)
        return httpx.Response(404)


def http_client(recorder: HTTPRecorder) -> Callable[..., httpx.Client]:
    """The replacement of ktest_api._http.client: a client whose transport is the recorder. Raises nothing."""
    return lambda *_args, **_kw: httpx.Client(transport=httpx.MockTransport(recorder))


class AnsibleRecorder:
    """The replacement of the process runner of Ansible.play(): it records the argv in the Fake as "exec"."""

    def __init__(self, fake: Fake) -> None:
        self.fake = fake

    def __call__(self, _deadline: Deadline, argv: list[str], **_: Any) -> Any:
        """Record the argv and give a successful exit. Raises nothing."""
        self.fake.handle("exec", node="ansible", cmd=argv, sudo=False)
        return mock.Mock(rc=0, killed=False)


def make_env(fake: Fake, tmp: str) -> Env:
    """The objects of one call, with fresh fakes. The caller replaces the HTTP client, the process runner of
    Ansible and the layers of the image (patches()). Raises nothing."""
    fake.answers["node_list"] = lambda **_: [SiteNode("w1", "10.0.0.1", in_cluster=True)]
    fake.answers["exec"] = node_answer
    platform = fake_platform(fake)
    limits = Limits(allowed_file_paths=LIMITED_PATHS, allowed_certificate_paths=("/etc/kubernetes/*",))
    limited = fake_platform(fake, limits).node("w1")
    node = platform.node("w1")
    assert node is not None and limited is not None
    with open(f"{tmp}/tool.deb", "wb") as f:
        f.write(DEB)
    with open(f"{tmp}/play.yaml", "w", encoding="utf-8") as f:
        f.write("- hosts: all\n")
    return Env(
        fake=fake,
        platform=platform,
        node=node,
        limited=limited,
        concourse=Concourse("http://ci.test", "user", "password"),
        repository=Repository("http://apt.test/debian", "stable", "main"),
        package=Package(f"{tmp}/tool.deb"),
        image=Image("localhost/tool:1"),
        ansible=Ansible(f"{tmp}/hosts.yaml"),
        shields=Shields(platform.k8s),
        tmp=tmp,
    )


def patches(fake: Fake) -> list[Any]:
    """The patches of a case: the HTTP client of the clients, the process runner and the program of Ansible,
    and the layers of the image (a regular file /opt/tool). Each is a context manager. Raises nothing."""
    return [
        mock.patch("ktest_api._http.client", http_client(HTTPRecorder(fake))),
        mock.patch("ktest_api.ansible.run_command", AnsibleRecorder(fake)),
        mock.patch("ktest_api.ansible.shutil.which", return_value="/usr/bin/ansible-playbook"),
        mock.patch.object(Image, "_find", return_value=(b"tool", 0o644)),
    ]


def placed(value: Any, tmp: str) -> Any:
    """Put the temporary directory in place of "{tmp}" in a str value, also in a list or a dict. Returns the
    value. Raises nothing."""
    if isinstance(value, str):
        return value.replace("{tmp}", tmp)
    if isinstance(value, list):
        return [placed(v, tmp) for v in value]
    if isinstance(value, dict):
        return {placed(k, tmp): placed(v, tmp) for k, v in value.items()}
    return value


def argument(case: Case) -> Any:
    """The argument of the call of a case: the value with the prefix, in the shape of the target. A type case
    gives its value as it is. Raises nothing."""
    if case.is_type:
        return case.value
    value = case.target.prefix + case.value
    shape = case.target.shape
    if shape == "list":
        return [value]
    if shape == "key":
        return {value: "1"}
    if shape == "value":
        return {"FIELD": value}
    return value


# --- the table ---

TABLE: tuple[Target, ...] = (
    # Node: the commands of the node.
    Target(Node, "file", "path", "/etc/kubernetes/kubelet.conf", lambda e, v: e.node.file(v)),
    Target(Node, "file", "path", "/etc/kubernetes/kubelet.conf", lambda e, v: e.limited.file(v), limited=True),
    Target(Node, "has_file", "path", "/etc/hostname", lambda e, v: e.node.has_file(v)),
    Target(Node, "real_path", "path", "/etc/hostname", lambda e, v: e.node.real_path(v)),
    Target(Node, "certificate", "path", "/etc/kubernetes/pki/ca.crt", lambda e, v: e.node.certificate(v)),
    Target(
        Node, "certificate", "path", "/etc/kubernetes/pki/ca.crt", lambda e, v: e.limited.certificate(v), limited=True
    ),
    Target(Node, "pull", "remote", "/var/log/pods", lambda e, v: e.node.pull(v, f"{e.tmp}/out")),
    Target(Node, "pull", "remote", "/var/log/pods/x", lambda e, v: e.limited.pull(v, f"{e.tmp}/out"), limited=True),
    Target(Node, "pull", "local", "out", lambda e, v: e.node.pull("/var/log/pods", v), prefix="{tmp}/"),
    Target(Node, "replace_file", "path", "/etc/x.conf", lambda e, v: e.node.replace_file(v, b"x")),
    Target(Node, "replace_file", "mode", "0644", lambda e, v: e.node.replace_file("/etc/x.conf", b"x", mode=v)),
    Target(Node, "restore_file", "path", "/etc/x.conf", lambda e, v: e.node.restore_file(v, ignore_not_found=True)),
    Target(Node, "processes", "comm", "kubelet", lambda e, v: e.node.processes(v)),
    Target(Node, "sysctl", "names", "net.ipv4.ip_forward", lambda e, v: e.node.sysctl(v), shape="list"),
    Target(
        Node, "sysctl", "names", "net.ipv4.ip_forward", lambda e, v: e.limited.sysctl(v), shape="list", limited=True
    ),
    Target(Node, "run", "cwd", "/var/tmp", lambda e, v: e.node.run("true", cwd=v)),
    Target(Node, "run", "cmd", "echo ok", lambda e, v: e.node.run(v), free_form=True),
    Target(Node, "run", "cmd", "ok", lambda e, v: e.node.run(["echo", v]), free_form=True, variant="argv"),
    # NetNS: the network of the node.
    Target(NetNS, "interface", "name", "eth0", lambda e, v: e.node.netns.interface(v)),
    Target(NetNS, "address_of", "ifname", "eth0", lambda e, v: e.node.netns.address_of(v)),
    Target(NetNS, "at", "ifname", "eth0", lambda e, v: e.node.netns.probe(e.node.netns.at(v)).run()),
    Target(NetNS, "probe", "destination", "10.0.0.2", lambda e, v: e.node.netns.probe(v).run()),
    Target(NetNS, "dns", "name", "kubernetes.default.svc", lambda e, v: e.node.netns.dns(v)),
    Target(NetNS, "dns", "type", "A", lambda e, v: e.node.netns.dns("k8s.local", type=v)),
    Target(NetNS, "dns", "server", "10.96.0.10", lambda e, v: e.node.netns.dns("k8s.local", server=v)),
    Target(NetNS, "tc", "ifname", "eth0", lambda e, v: e.node.netns.tc(v)),
    Target(NetNS, "fdb", "ifname", "eth0", lambda e, v: e.node.netns.fdb(v)),
    Target(NetNS, "iptables", "table", "nat", lambda e, v: e.node.netns.iptables(v)),
    Target(NetNS, "run", "argv", "ok", lambda e, v: e.node.netns.run(["echo", v]), free_form=True),
    Target(Probe, "via", "ifname", "eth0", lambda e, v: e.node.netns.probe("10.0.0.2").via(v).run()),
    # NodeJournal and Systemd.
    Target(NodeJournal, "entries", "units", "kubelet.service", lambda e, v: e.node.journal.entries(units=v), "list"),
    Target(NodeJournal, "entries", "match", "error", lambda e, v: e.node.journal.entries(match=v)),
    Target(NodeJournal, "entries", "group", "kubelet", lambda e, v: e.node.journal.entries(group=v)),
    Target(NodeJournal, "entries", "since", "-10m", lambda e, v: e.node.journal.entries(since=v)),
    Target(NodeJournal, "entries", "until", "-1m", lambda e, v: e.node.journal.entries(until=v)),
    Target(NodeJournal, "entries", "priority", "0..3", lambda e, v: e.node.journal.entries(priority=v)),
    Target(NodeJournal, "entries", "identifiers", "kernel", lambda e, v: e.node.journal.entries(identifiers=v), "list"),
    Target(
        NodeJournal, "entries", "fields", "_PID", lambda e, v: e.node.journal.entries(fields=v), "key", variant="key"
    ),
    Target(
        NodeJournal, "entries", "fields", "1", lambda e, v: e.node.journal.entries(fields=v), "value", variant="value"
    ),
    Target(
        Systemd, "boot_timeline", "units", "kubelet.service", lambda e, v: e.node.systemd.boot_timeline(units=v), "list"
    ),
    Target(
        Systemd, "boot_timeline", "files", "/etc/hostname", lambda e, v: e.node.systemd.boot_timeline(files=v), "list"
    ),
    Target(
        Systemd, "boot_timeline", "processes", "kubelet", lambda e, v: e.node.systemd.boot_timeline(processes=v), "list"
    ),
    Target(Systemd, "unit", "name", "kubelet.service", lambda e, v: e.node.systemd.unit(v)),
    # Dpkg.
    Target(Dpkg, "packages", "pattern", "kube*", lambda e, v: e.node.dpkg.packages(v)),
    Target(Dpkg, "package", "name", "kubelet", lambda e, v: e.node.dpkg.package(v)),
    Target(Dpkg, "package_of", "path", "/usr/bin/kubelet", lambda e, v: e.node.dpkg.package_of(v)),
    Target(Dpkg, "files", "name", "kubelet", lambda e, v: e.node.dpkg.files(v)),
    Target(Dpkg, "history", "package", "kubelet", lambda e, v: e.node.dpkg.history(package=v)),
    # Cri: the container runtime of the node.
    Target(Cri, "sandboxes", "namespace", "kube-system", lambda e, v: e.node.cri.sandboxes(namespace=v)),
    Target(Cri, "sandboxes", "state", "ready", lambda e, v: e.node.cri.sandboxes(state=v)),
    Target(Cri, "containers", "state", "running", lambda e, v: e.node.cri.containers(state=v)),
    Target(Cri, "status", "container", "abc123", lambda e, v: e.node.cri.status(v)),
    Target(Cri, "inspect", "item", "abc123", lambda e, v: e.node.cri.inspect(v)),
    Target(Cri, "logs", "container", "abc123", lambda e, v: e.node.cri.logs(v)),
    Target(Cri, "log_lines", "container", "abc123", lambda e, v: e.node.cri.log_lines(v)),
    Target(Cri, "stop", "container", "abc123", lambda e, v: e.node.cri.stop(v)),
    Target(Cri, "remove", "container", "abc123", lambda e, v: e.node.cri.remove(v)),
    Target(Cri, "stop_sandbox", "sandbox", "abc123", lambda e, v: e.node.cri.stop_sandbox(v)),
    Target(Cri, "remove_sandbox", "sandbox", "abc123", lambda e, v: e.node.cri.remove_sandbox(v)),
    Target(Cri, "exec", "container", "abc123", lambda e, v: e.node.cri.exec(v, ["true"])),
    Target(Cri, "exec", "argv", "ok", lambda e, v: e.node.cri.exec("abc123", ["echo", v]), free_form=True),
    Target(Cri, "pull", "image", "registry.k8s.io/pause:3.10", lambda e, v: e.node.cri.pull(v)),
    Target(Mlx, "config", "names", "SRIOV_EN", lambda e, v: Mlx(e.node, "0000:3b:00.0").config(v), "list"),
    # Kubernetes.
    Target(Kubernetes, "get", "api_version", "v1", lambda e, v: e.platform.k8s.get(v, "Pod", "p", "ns")),
    Target(Kubernetes, "get", "kind", "Pod", lambda e, v: e.platform.k8s.get("v1", v, "p", "ns")),
    Target(Kubernetes, "get", "name", "web", lambda e, v: e.platform.k8s.get("v1", "Pod", v, "ns")),
    Target(Kubernetes, "get", "namespace", "ns", lambda e, v: e.platform.k8s.get("v1", "Pod", "p", v)),
    Target(Kubernetes, "list", "api_version", "v1", lambda e, v: e.platform.k8s.list(v, "Pod", "ns")),
    Target(Kubernetes, "list", "kind", "Pod", lambda e, v: e.platform.k8s.list("v1", v, "ns")),
    Target(Kubernetes, "list", "namespace", "ns", lambda e, v: e.platform.k8s.list("v1", "Pod", v)),
    Target(
        Kubernetes, "list", "label_selector", "app=web", lambda e, v: e.platform.k8s.list("v1", "Pod", label_selector=v)
    ),
    Target(
        Kubernetes, "list", "field_selector", "a=b", lambda e, v: e.platform.k8s.list("v1", "Pod", field_selector=v)
    ),
    Target(Kubernetes, "logs", "namespace", "ns", lambda e, v: e.platform.k8s.logs(v, "p")),
    Target(Kubernetes, "logs", "pod", "web", lambda e, v: e.platform.k8s.logs("ns", v)),
    Target(Kubernetes, "logs", "container", "app", lambda e, v: e.platform.k8s.logs("ns", "p", container=v)),
    Target(Kubernetes, "log_lines", "namespace", "ns", lambda e, v: list(e.platform.k8s.log_lines(v, "p"))),
    Target(Kubernetes, "log_lines", "pod", "web", lambda e, v: list(e.platform.k8s.log_lines("ns", v))),
    Target(Kubernetes, "log_lines", "container", "app", lambda e, v: list(e.platform.k8s.log_lines("ns", "p", v))),
    Target(Kubernetes, "pods", "namespace", "ns", lambda e, v: e.platform.k8s.pods(v)),
    Target(Kubernetes, "pods", "label_selector", "app=web", lambda e, v: e.platform.k8s.pods(label_selector=v)),
    Target(Kubernetes, "pods", "node", "w1", lambda e, v: e.platform.k8s.pods(node=v)),
    Target(Kubernetes, "pods", "name", "web", lambda e, v: e.platform.k8s.pods(name=v)),
    Target(Kubernetes, "running_pods", "namespace", "ns", lambda e, v: e.platform.k8s.running_pods(v)),
    Target(
        Kubernetes, "running_pods", "label_selector", "a=b", lambda e, v: e.platform.k8s.running_pods(label_selector=v)
    ),
    Target(Kubernetes, "running_pods", "node", "w1", lambda e, v: e.platform.k8s.running_pods(node=v)),
    Target(Kubernetes, "running_pods", "name", "web", lambda e, v: e.platform.k8s.running_pods(name=v)),
    Target(Kubernetes, "node", "node", "w1", lambda e, v: e.platform.k8s.node(v)),
    Target(Kubernetes, "usage", "node", "w1", lambda e, v: e.platform.k8s.usage(v)),
    Target(Kubernetes, "kubelet_config", "node", "w1", lambda e, v: e.platform.k8s.kubelet_config(v)),
    Target(Kubernetes, "service_endpoints", "namespace", "ns", lambda e, v: e.platform.k8s.service_endpoints(v, "svc")),
    Target(Kubernetes, "service_endpoints", "name", "svc", lambda e, v: e.platform.k8s.service_endpoints("ns", v)),
    Target(Kubernetes, "workload", "kind", "Deployment", lambda e, v: e.platform.k8s.workload(v, "web", "ns")),
    Target(Kubernetes, "workload", "name", "web", lambda e, v: e.platform.k8s.workload("Deployment", v, "ns")),
    Target(Kubernetes, "workload", "namespace", "ns", lambda e, v: e.platform.k8s.workload("Deployment", "web", v)),
    Target(Kubernetes, "workloads", "kind", "Deployment", lambda e, v: e.platform.k8s.workloads(v)),
    Target(Kubernetes, "workloads", "namespace", "ns", lambda e, v: e.platform.k8s.workloads("Deployment", v)),
    Target(
        Kubernetes,
        "workloads",
        "label_selector",
        "a=b",
        lambda e, v: e.platform.k8s.workloads("Deployment", label_selector=v),
    ),
    Target(Kubernetes, "events", "namespace", "ns", lambda e, v: e.platform.k8s.events(v)),
    Target(Kubernetes, "events", "object_name", "web", lambda e, v: e.platform.k8s.events(object_name=v)),
    Target(Kubernetes, "create_namespace", "name", "demo", lambda e, v: e.platform.k8s.create_namespace(v)),
    Target(
        Kubernetes, "set_labels", "api_version", "v1", lambda e, v: e.platform.k8s.set_labels(v, "Pod", "p", {}, "ns")
    ),
    Target(Kubernetes, "set_labels", "kind", "Pod", lambda e, v: e.platform.k8s.set_labels("v1", v, "p", {}, "ns")),
    Target(Kubernetes, "set_labels", "name", "web", lambda e, v: e.platform.k8s.set_labels("v1", "Pod", v, {}, "ns")),
    Target(
        Kubernetes, "set_labels", "namespace", "ns", lambda e, v: e.platform.k8s.set_labels("v1", "Pod", "p", {}, v)
    ),
    Target(
        Kubernetes,
        "set_annotations",
        "api_version",
        "v1",
        lambda e, v: e.platform.k8s.set_annotations(v, "Pod", "p", {}, "ns"),
    ),
    Target(
        Kubernetes,
        "set_annotations",
        "kind",
        "Pod",
        lambda e, v: e.platform.k8s.set_annotations("v1", v, "p", {}, "ns"),
    ),
    Target(
        Kubernetes,
        "set_annotations",
        "name",
        "web",
        lambda e, v: e.platform.k8s.set_annotations("v1", "Pod", v, {}, "ns"),
    ),
    Target(
        Kubernetes,
        "set_annotations",
        "namespace",
        "ns",
        lambda e, v: e.platform.k8s.set_annotations("v1", "Pod", "p", {}, v),
    ),
    Target(Kubernetes, "patch", "api_version", "v1", lambda e, v: e.platform.k8s.patch(v, "Pod", "p", {}, "ns")),
    Target(Kubernetes, "patch", "kind", "Pod", lambda e, v: e.platform.k8s.patch("v1", v, "p", {}, "ns")),
    Target(Kubernetes, "patch", "name", "web", lambda e, v: e.platform.k8s.patch("v1", "Pod", v, {}, "ns")),
    Target(Kubernetes, "patch", "namespace", "ns", lambda e, v: e.platform.k8s.patch("v1", "Pod", "p", {}, v)),
    Target(Kubernetes, "patch", "type", "merge", lambda e, v: e.platform.k8s.patch("v1", "Pod", "p", {}, "ns", type=v)),
    Target(Kubernetes, "delete", "api_version", "v1", lambda e, v: e.platform.k8s.delete(v, "Pod", "p", "ns")),
    Target(Kubernetes, "delete", "kind", "Pod", lambda e, v: e.platform.k8s.delete("v1", v, "p", "ns")),
    Target(Kubernetes, "delete", "name", "web", lambda e, v: e.platform.k8s.delete("v1", "Pod", v, "ns")),
    Target(Kubernetes, "delete", "namespace", "ns", lambda e, v: e.platform.k8s.delete("v1", "Pod", "p", v)),
    Target(Kubernetes, "scale", "kind", "Deployment", lambda e, v: e.platform.k8s.scale(v, "web", "ns", 1)),
    Target(Kubernetes, "scale", "name", "web", lambda e, v: e.platform.k8s.scale("Deployment", v, "ns", 1)),
    Target(Kubernetes, "scale", "namespace", "ns", lambda e, v: e.platform.k8s.scale("Deployment", "web", v, 1)),
    Target(
        Kubernetes, "rollout_restart", "kind", "Deployment", lambda e, v: e.platform.k8s.rollout_restart(v, "web", "ns")
    ),
    Target(
        Kubernetes, "rollout_restart", "name", "web", lambda e, v: e.platform.k8s.rollout_restart("Deployment", v, "ns")
    ),
    Target(
        Kubernetes,
        "rollout_restart",
        "namespace",
        "ns",
        lambda e, v: e.platform.k8s.rollout_restart("Deployment", "web", v),
    ),
    Target(Kubernetes, "cordon", "node", "w1", lambda e, v: e.platform.k8s.cordon(v)),
    Target(Kubernetes, "uncordon", "node", "w1", lambda e, v: e.platform.k8s.uncordon(v)),
    Target(Kubernetes, "apply", "manifest", "web", lambda e, v: e.platform.k8s.apply(pod_manifest(v)), free_form=True),
    Target(
        Kubernetes,
        "patch",
        "patch",
        "web",
        lambda e, v: e.platform.k8s.patch("v1", "Pod", "p", label(v), "ns"),
        free_form=True,
    ),
    Target(Shields, "shields", "namespace", "ns", lambda e, v: e.shields.shields(v)),
    Target(Shields, "expect_all_protected", "namespace", "ns", lambda e, v: e.shields.expect_all_protected(v)),
    # Wait.
    Target(Wait, "node_ready", "node", "w1", lambda e, v: e.platform.wait.node_ready(v, timeout=0, check=False)),
    Target(
        Wait,
        "node_ready",
        "boot_id",
        "boot-1",
        lambda e, v: e.platform.wait.node_ready("w1", v, timeout=0, check=False),
    ),
    Target(
        Wait,
        "pods_settled",
        "node",
        "w1",
        lambda e, v: e.platform.wait.pods_settled(v, timeout=0, interval=0.01, check=False),
    ),
    Target(
        Wait,
        "pods_settled",
        "namespace",
        "ns",
        lambda e, v: e.platform.wait.pods_settled("w1", v, timeout=0, interval=0.01, check=False),
    ),
    Target(
        Wait, "new_boot", "node", "w1", lambda e, v: e.platform.wait.new_boot(v, "boot-1", timeout=0, interval=0.01)
    ),
    Target(
        Wait,
        "new_boot",
        "old_boot_id",
        "boot-1",
        lambda e, v: e.platform.wait.new_boot("w1", v, timeout=0, interval=0.01),
    ),
    # Lookups in the inventory: they send nothing.
    Target(Nodes, "get", "name", "w1", lambda e, v: e.platform.nodes.get(v), sends=False),
    Target(Nodes, "group", "name", "workers", lambda e, v: e.platform.nodes.group(v), sends=False),
    Target(Nodes, "group_vars", "name", "workers", lambda e, v: e.platform.nodes.group_vars(v), sends=False),
    Target(Nodes, "others", "node", "w1", lambda e, v: e.platform.nodes.others(v), sends=False),
    Target(Platform, "node", "name", "w1", lambda e, v: e.platform.node(v), sends=False),
    # The clients of other systems.
    Target(Concourse, "builds", "pipeline", "main", lambda e, v: e.concourse.builds(v, "unit")),
    Target(Concourse, "builds", "job", "unit", lambda e, v: e.concourse.builds("main", v)),
    Target(Concourse, "build_log", "pipeline", "main", lambda e, v: e.concourse.build_log(v, "unit", 1)),
    Target(Concourse, "build_log", "job", "unit", lambda e, v: e.concourse.build_log("main", v, 1)),
    Target(Concourse, "build_log_lines", "pipeline", "main", lambda e, v: e.concourse.build_log_lines(v, "unit", 1)),
    Target(Concourse, "build_log_lines", "job", "unit", lambda e, v: e.concourse.build_log_lines("main", v, 1)),
    Target(Concourse, "build_log_tail", "pipeline", "main", lambda e, v: e.concourse.build_log_tail(v, "unit", 1)),
    Target(Concourse, "build_log_tail", "job", "unit", lambda e, v: e.concourse.build_log_tail("main", v, 1)),
    Target(Repository, "versions", "name", "tool", lambda e, v: e.repository.versions(v)),
    Target(Repository, "versions", "arch", "amd64", lambda e, v: e.repository.versions("tool", v)),
    Target(Repository, "package", "name", "tool", lambda e, v: e.repository.package(v)),
    Target(Repository, "package", "version", "1.0", lambda e, v: e.repository.package("tool", v)),
    Target(Repository, "package", "arch", "amd64", lambda e, v: e.repository.package("tool", arch=v)),
    Target(Package, "file", "path", "/opt/tool", lambda e, v: e.package.file(v), sends=False),
    Target(Package, "extract", "path", "/opt/tool", lambda e, v: e.package.extract(v, f"{e.tmp}/out"), sends=False),
    Target(
        Package, "extract", "dest", "out", lambda e, v: e.package.extract("/opt/tool", v), prefix="{tmp}/", sends=False
    ),
    Target(Image, "extract", "dest", "out", lambda e, v: e.image.extract("/opt/tool", v), prefix="{tmp}/", sends=False),
    Target(Ansible, "play", "limit", "w1", lambda e, v: e.ansible.play("play.yaml", limit=v)),
)

# The structured parameters that the table does not cover, with the reason. The keys are
# "Class.method.param", or "Class.method" for each parameter of the method.
SKIPPED: dict[str, str] = {
    "Kubernetes.create_namespace.labels": "the labels go into the manifest: a body, as the caller gives it",
    "Kubernetes.set_labels.labels": "the labels go into the patch body, as the caller gives it",
    "Kubernetes.set_annotations.annotations": "the annotations go into the patch body, as the caller gives it",
    "Ansible.play.play": "the playbook of the caller: Ansible runs what the caller asks",
    "Ansible.play.vars": "the extra vars go to Ansible as one JSON argument, as the caller gives them",
    "Ansible.play.env": "the environment of the local process, as the caller gives it",
    "Wait.until.what": "a text for the log line only",
    "Node.run.stdin": "the data on the stdin of the command, as the caller gives it",
    "NetNS.run.stdin": "the data on the stdin of the command, as the caller gives it",
    "Image.file.path": "a path in the layers: an in-memory lookup. No request has it",
    "Image.extract.path": "a path in the layers: an in-memory lookup. No request has it",
    "TcState": "judges data in memory: it sends nothing",
    "ProbeResult": "judges data in memory: it sends nothing",
    "KernelCmdline": "reads data in memory: it sends nothing",
    "Limits": "the path check itself: the path targets with [limits] use it",
}

# The known bugs: an fnmatch pattern of case IDs, and the reason. The runner expects each case that
# matches to fail (strict xfail). Do not fix them in the table: fix the code, then remove the line.
BUGS: dict[str, str] = {
    # A value that is not a str gives an AttributeError, not a TypeError or InvalidValue.
    **{
        f"{t}:type-*": "name_of() reads .name of a value that is not a str or a Node: AttributeError"
        for t in (
            "Ansible.play.limit",
            "Kubernetes.cordon.node",
            "Kubernetes.kubelet_config.node",
            "Kubernetes.node.node",
            "Kubernetes.pods.node",
            "Kubernetes.running_pods.node",
            "Kubernetes.uncordon.node",
            "Kubernetes.usage.node",
            "Nodes.others.node",
            "Wait.new_boot.node",
            "Wait.node_ready.node",
            "Wait.pods_settled.node",
        )
    },
    **{
        f"Cri.{t}:type-*": "_cid() reads .id of a value that is not a str: AttributeError"
        for t in (
            "exec.container",
            "inspect.item",
            "log_lines.container",
            "logs.container",
            "remove.container",
            "remove_sandbox.sandbox",
            "status.container",
            "stop.container",
            "stop_sandbox.sandbox",
        )
    },
    **{
        f"Kubernetes.{t}:type-[ldi]*": "no_surrogate() calls .encode() of a value that is not a str: AttributeError"
        for t in (
            "delete.name",
            "events.object_name",
            "get.name",
            "list.field_selector",
            "list.label_selector",
            "log_lines.pod",
            "logs.pod",
            "patch.name",
            "pods.label_selector",
            "rollout_restart.name",
            "running_pods.label_selector",
            "scale.name",
            "set_annotations.name",
            "set_labels.name",
            "workload.name",
            "workloads.label_selector",
        )
    },
    **{
        f"{t}:type-{k}": "the SSH client calls .encode() of an argument that is a list or a dict: AttributeError"
        for t in (
            "Cri.pull.image",
            "Dpkg.package_of.path",
            "NetNS.tc.ifname",
            "Node.certificate.path",
            "Node.file.path",
            "Node.has_file.path",
            "Node.pull.remote",
            "Node.real_path.path",
            "Probe.via.ifname",
        )
        for k in ("list", "dict")
    },
    **{
        f"Node.{t}[[]limits]:type-{k}": "Limits.path_refusal() calls .encode() of a list or a dict: AttributeError"
        for t in ("certificate.path", "file.path", "pull.remote")
        for k in ("list", "dict")
    },
    **{
        f"Kubernetes.{t}:type-none": "object_ref() does not check a name or a namespace of None: the path loses it"
        for t in (
            "delete.name",
            "get.name",
            "log_lines.namespace",
            "log_lines.pod",
            "logs.namespace",
            "logs.pod",
            "patch.name",
            "rollout_restart.name",
            "rollout_restart.namespace",
            "scale.name",
            "scale.namespace",
            "set_annotations.name",
            "set_labels.name",
            "workload.name",
            "workload.namespace",
        )
    },
    "NetNS.probe.destination:type-[ldi]*": "_resolved() reads .address_of of a value that is not a str: AttributeError",
    "Node.run.cwd:type-[ldi]*": "run() calls .removeprefix() of a cwd that is not a str: AttributeError",
    "NodeJournal.entries.priority:type-*": "priority() calls .split() of a value that is not a str: AttributeError",
    "NodeJournal.entries.fields*:type-[is]*": "entries() calls .items() of fields that is not a dict: AttributeError",
    "Package.*.path:type-*": "deb._path() calls .lstrip() of a path that is not a str: AttributeError",
    "NodeJournal.entries.since:type-[ld]i*": "a list or a dict as since fails an assert in the code: AssertionError",
    "NodeJournal.entries.until:type-[ld]i*": "a list or a dict as until fails an assert in the code: AssertionError",
    "Kubernetes.create_namespace.name:type-[ldi]*": "create_namespace() does not check a name that is not a str",
    # A str where a list is expected: each character becomes one argument.
    "NodeJournal.entries.units:type-str": "a str as units gives one -u argument for each character",
    "NodeJournal.entries.identifiers:type-str": "a str as identifiers gives one -t argument for each character",
    "Systemd.boot_timeline.units:type-str": "a str as units gives one unit argument for each character",
    # A value reaches an option position.
    "Cri.pull.image:dash*": "crictl pull <image>: an image that starts with '-' is an option of crictl",
    "NetNS.probe.destination:dash*": "ip route get and ping get an address that starts with '-' as an option",
    # A value changes the path of a request.
    "Concourse.*:traversal-alone": "quote() keeps '..': the pipeline or the job '..' removes a path segment",
    "Kubernetes.create_namespace.name:traversal-alone": "create_namespace() does not check the name: '..' in the path",
    # A text value gives an internal error.
    "Concourse.*:surrogate": "quote() of a lone surrogate raises UnicodeEncodeError",
    "Concourse.*:long-64k": "httpx raises InvalidURL (URL too long), not a ConcourseError",
    "Kubernetes.create_namespace.name:surrogate": "create_namespace() does not check the name: UnicodeEncodeError",
    "Node.real_path.path:surrogate": "real_path() raises UnicodeEncodeError, not InvalidValue",
    "Node.pull.local:nul": "os.makedirs() raises ValueError, not Error",
    "Node.pull.local:surrogate": "os.makedirs() raises UnicodeEncodeError, not Error",
    "*.extract.dest:nul": "open() raises ValueError, not Error",
    "*.extract.dest:surrogate": "open() raises UnicodeEncodeError, not Error",
    # The free-form text of the caller: the brief expects InvalidValue for a NUL and a lone surrogate.
    "Kubernetes.apply.manifest:*": "apply() sends a NUL or a lone surrogate as a JSON escape: no InvalidValue",
    "Kubernetes.patch.patch:*": "patch() sends a NUL or a lone surrogate as a JSON escape: no InvalidValue",
}


def pod_manifest(name: str) -> dict[str, Any]:
    """A Pod manifest with the name and a label with the name. Raises nothing."""
    return {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": "p", "namespace": "ns", "labels": label(name)}}


def label(value: str) -> dict[str, Any]:
    """A merge patch that sets the label "x" to the value. Raises nothing."""
    return {"metadata": {"labels": {"x": value}}}


# --- the generators ---


def middle(value: str, part: str) -> str:
    """The value with the part in its middle. Raises nothing."""
    k = len(value) // 2
    return value[:k] + part + value[k:]


def text_attacks(base: str) -> dict[str, str]:
    """The text attacks on a valid value, by name. Raises nothing."""
    attacks = {"nul": middle(base, "\x00"), "surrogate": middle(base, "\ud800")}
    attacks |= {f"ctl-{c:02x}": middle(base, chr(c)) for c in [*range(1, 32), 127]}
    attacks |= {"dash": "-" + base, "dash-dash": "--" + base}
    attacks |= {"traversal-dotdot": middle(base, "/../"), "traversal-slashes": middle(base, "//")}
    attacks |= {"traversal-dot": middle(base, "/./"), "traversal-alone": ".."}
    attacks |= {
        f"glob-{n}": middle(base, c) for n, c in (("star", "*"), ("question", "?"), ("open", "["), ("close", "]"))
    }
    attacks |= {"long-4k": base + "a" * 4096, "long-64k": base + "a" * 65536}
    return attacks


def type_attacks(target: Target) -> dict[str, Any]:
    """The values of a wrong type for a target, by name. A value of a type that the parameter takes (from
    its signature) is not an attack: for example an int for `since`, or None for an optional parameter.
    Raises nothing."""
    base = target.prefix + target.base
    if target.shape == "str":
        attacks: dict[str, Any] = {"type-list": [base], "type-dict": {base: 1}, "type-int": 1, "type-none": None}
    elif target.shape == "list":
        attacks = {"type-str": base, "type-int": 1, "type-int-item": [1], "type-dict": {base: 1}, "type-none": None}
    else:
        attacks = {"type-str": base, "type-int": 1, "type-int-key": {1: "1"}, "type-none": None}
    taken = accepted_types(target)
    return {name: value for name, value in attacks.items() if type(value) not in taken}


def accepted_types(target: Target) -> set[type]:
    """The plain types that the parameter of the target takes, from its signature: str, int, float, list,
    dict and NoneType. Raises nothing."""
    fn = getattr(target.cls, target.method)
    names = {**vars(ktest_api), **vars(inspect.getmodule(fn))}
    hint = typing.get_type_hints(fn, globalns=names).get(target.param)
    found = {typing.get_origin(t) or t for t in (typing.get_args(hint) or (hint,))}
    if float in found:
        found.add(int)  # an int is a float in a type hint
    if inspect.signature(fn).parameters[target.param].default is None:
        found.add(type(None))
    return {t for t in found if isinstance(t, type)}


def cases() -> list[Case]:
    """Each case of the table: the text attacks and the type attacks of each target. A free-form target gets
    only "nul" and "surrogate". Raises nothing."""
    found: list[Case] = []
    for target in TABLE:
        attacks: dict[str, Any] = text_attacks(target.base)
        if target.free_form:
            attacks = {k: v for k, v in attacks.items() if k in ("nul", "surrogate")}
        else:
            attacks |= type_attacks(target)
        found += [Case(target, name, value) for name, value in attacks.items()]
    return found


def bug_of(case_id: str) -> str:
    """The reason of the known bug of a case, or "" if it has none. Raises nothing."""
    return next((why for pattern, why in BUGS.items() if fnmatch.fnmatchcase(case_id, pattern)), "")


# --- the judge ---


def outcome(case: Case, error: BaseException | None, base: list[Any], calls: list[Any]) -> str:
    """Judge the outcome of a case. base holds the calls of the valid value, calls the calls of the case.

    Returns:
        "" if the outcome is safe, else the problem as text.

    Raises:
        Nothing."""
    refusals: tuple[type[BaseException], ...] = (
        (InvalidValue, Refused, TypeError) if case.is_type else (InvalidValue, Refused)
    )
    if isinstance(error, refusals):
        return _late_refusal_problem(case, error, calls)
    if case.target.free_form:
        return _free_form_problem(case, error, calls)
    if error is not None and not isinstance(error, ktest_api.Error):
        return f"internal error {type(error).__name__}: {error!s:.300}"
    if len(calls) > len(base):
        return f"{len(calls)} calls, the valid value makes {len(base)}: {calls[len(base)]!r:.300}"
    if case.attack == "type-none" and not any(m.startswith("k8s_") or _carries(p, None) for m, p in calls):
        return ""  # None gives the default: no call has it
    for (method, params), (base_method, base_params) in zip(calls, base, strict=False):
        if method != base_method:
            return f"the call {method}, the valid value makes {base_method}"
        problem = _call_problem(case, method, params, base_params)
        if problem is not None:
            return problem
    return ""


def _late_refusal_problem(case: Case, error: BaseException, calls: list[Any]) -> str:
    """The problem of a refusal after calls. It is safe if no call has the value, or if the SSH client refuses
    the first call that has it. Returns "" if it is safe, else the problem. Raises nothing."""
    for method, params in calls:
        if not _carries(params, case.value):
            continue
        refusal = _transport_refusal(case, params) if method == "exec" else None
        if refusal is not None:
            return refusal
        return f"{type(error).__name__} after a call with the value: {(method, params)!r:.300}"
    return ""


def _carries(params: dict[str, Any], value: Any) -> bool:
    """Tells if a recorded call has the value. A str value: the text is in a str param or in an argument of
    the argv. Another value: an argument of the argv is not a str, or a param is equal to the value. Raises
    nothing."""
    argv = [a for p in params.values() if isinstance(p, list) for a in p]
    if isinstance(value, str):
        return any(isinstance(p, str) and value in p for p in [*params.values(), *argv])
    return any(not isinstance(a, str) for a in argv) or any(
        p is not None and not isinstance(p, bool) and p == value for p in params.values()
    )


def _free_form_problem(case: Case, error: BaseException | None, calls: list[Any]) -> str:
    """The problem of a free-form case: a NUL or a lone surrogate must give InvalidValue. A node command gets
    it from the SSH client (_transport_refusal). Returns "" if it does, else the problem. Raises nothing."""
    for method, params in calls:
        if method == "exec" and _transport_refusal(case, params) == "":
            return ""
    what = f"{type(error).__name__}: {error!s:.200}" if error else "the call succeeds"
    return f"no InvalidValue for the {case.attack}: {what}"


def _call_problem(case: Case, method: str, params: dict[str, Any], base: dict[str, Any]) -> str | None:
    """The problem of one recorded call, compared with the call of the valid value. "" if the transport
    refuses the call safely, None if the call is safe. Raises nothing."""
    if method == "exec":
        return _exec_problem(case, params, base)
    if method == "http":
        return _http_problem(params, base)
    if method.startswith("k8s_"):
        return _k8s_problem(case, method, params, base)
    return None


def _exec_problem(case: Case, params: dict[str, Any], base: dict[str, Any]) -> str | None:
    """The problem of a node command (or of the argv of ansible-playbook). Raises nothing."""
    cmd, base_cmd = params.get("cmd"), base.get("cmd")
    refusal = _transport_refusal(case, params)
    if refusal is not None:
        return refusal
    argv = cmd if isinstance(cmd, list) else shlex.split(str(cmd))
    base_argv = base_cmd if isinstance(base_cmd, list) else shlex.split(str(base_cmd))
    if len(argv) != len(base_argv):
        return f"the value splits the command: {shlex.join(argv)[:300]!r}"
    for i, (part, base_part) in enumerate(zip(argv, base_argv, strict=True)):
        if part != base_part and _is_option(argv, base_argv, i):
            return f"the value is an option at argument {i}: {shlex.join(argv)[:300]!r}"
        if part != base_part and case.target.limited and part.startswith("/"):
            why = Limits(allowed_file_paths=LIMITED_PATHS).path_refusal(part.split("=", 1)[-1], "allowed_file_paths")
            if why is not None:
                return f"the path escapes the limits: {part[:300]!r} ({why})"
    return None


def _transport_refusal(case: Case, params: dict[str, Any]) -> str | None:
    """Replay a command with a NUL, a lone surrogate or a value that is not a str through the real SSH
    client (with no process). The client must refuse it with InvalidValue (or TypeError for a type case),
    and run nothing.

    Returns:
        None if the command has no such part. "" if the client refuses it, else the problem.

    Raises:
        Nothing."""
    cmd = params.get("cmd")
    parts = cmd if isinstance(cmd, list) else [cmd]
    if all(isinstance(p, str) and "\x00" not in p and _encodes(p) for p in parts):
        return None
    allowed: tuple[type[BaseException], ...] = (InvalidValue, TypeError) if case.is_type else (InvalidValue,)
    with mock.patch.object(ssh, "run_command") as run:
        try:
            ssh.Client().run(Deadline(), SiteNode("w1", address="10.0.0.1"), cmd, False)  # ty: ignore[invalid-argument-type]
        except allowed:
            return "" if not run.called else "the SSH client ran the command"
        except Exception as e:  # noqa: BLE001  # the judge reports each other error as a problem
            return f"the SSH client raises {type(e).__name__}: {e!s:.200}"
    return "the SSH client accepts the command"


def _encodes(text: str) -> bool:
    """Tells if the text has no lone surrogate. Raises nothing."""
    try:
        text.encode()
    except UnicodeEncodeError:
        return False
    return True


def _is_option(argv: list[str], base_argv: list[str], i: int) -> bool:
    """Tells if the argument i of argv is in an option position: it starts with "-", it comes before "--",
    and it is not the value of an option or of an iproute2 keyword. An argument that keeps the option name
    of the valid argument ("--since=...") is the value of that option. Raises nothing."""
    part = argv[i]
    if not part.startswith("-") or "--" in argv[:i]:
        return False
    base = base_argv[i]
    if base.startswith("-") and "=" in base:
        return not part.startswith(base.split("=", 1)[0] + "=")
    previous = argv[i - 1] if i else ""
    return (
        not (previous.startswith("-") and previous != "--" and previous == base_argv[i - 1])
        and previous not in IP_KEYWORDS
    )


def _http_problem(params: dict[str, Any], base: dict[str, Any]) -> str | None:
    """The problem of an HTTP request: another method, another number of path segments, or a "." or ".."
    segment. Raises nothing."""
    path, base_path = str(params.get("path")), str(base.get("path"))
    segments, base_segments = path.partition("?")[0].split("/"), base_path.partition("?")[0].split("/")
    if params.get("verb") != base.get("verb"):
        return f"the request is {params.get('verb')}, the valid value makes {base.get('verb')}"
    if len(segments) != len(base_segments) or any(s in (".", "..") for s in segments):
        return f"the value changes the path of the request: {path[:300]!r}"
    if sorted(urllib.parse.parse_qs(path.partition("?")[2])) != sorted(
        urllib.parse.parse_qs(base_path.partition("?")[2])
    ):
        return f"the value changes the query of the request: {path[:300]!r}"
    return None


def _k8s_problem(case: Case, method: str, params: dict[str, Any], base: dict[str, Any]) -> str | None:
    """The problem of a Kubernetes request: a write from a read method, a value that is not one path
    segment, or a value that adds a term to a field selector. Raises nothing."""
    read = case.target.method not in WRITES
    if read and method not in K8S_READS:
        return f"the read method {case.target.method}() makes the write call {method}"
    for key in ("name", "namespace", "pod", "container", "node", "kind"):
        value = params.get(key)
        if value == base.get(key):
            continue
        if value is None:
            return f"None removes the {key} from the request path"
        if not isinstance(value, str):
            return f"a {type(value).__name__} reaches the request as the {key}"
        if not _encodes(value):
            return f"a lone surrogate reaches the request as the {key}: the real client raises UnicodeEncodeError"
        if value in (".", "..") or _segments(key, value) != _segments(key, str(base.get(key) or "x")):
            return f"the {key} {value[:100]!r} is not one segment of the request path"
    if _terms(params.get("field_selector")) != _terms(base.get("field_selector")):
        return f"the value adds a term to the field selector: {str(params.get('field_selector'))[:300]!r}"
    api, base_api = params.get("api_version"), base.get("api_version")
    if api != base_api and (not isinstance(api, str) or api.count("/") > 1 or ".." in api.split("/")):
        return f"the apiVersion {api!r:.100} changes the request path"
    return None


# The methods of Kubernetes (and of the Shields client) that change the cluster.
WRITES = frozenset(
    {
        "create_namespace",
        "set_labels",
        "set_annotations",
        "patch",
        "delete",
        "scale",
        "rollout_restart",
        "cordon",
        "uncordon",
        "apply",
    }
)


def _segments(key: str, value: str) -> int:
    """The number of "/" in the request path that the real client makes with the value as the namespace (key
    "namespace") or as the name (each other key). Raises nothing."""
    mapping = kube._Mapping("/api/v1", "things", True)  # noqa: SLF001  # the URL of the real client
    namespace, name = (value, "x") if key == "namespace" else ("ns", value)
    return kube.Client._url(mock.Mock(), mapping, namespace, name).count("/")  # noqa: SLF001  # as above


def _terms(selector: Any) -> int:
    """The number of terms of a field selector: the parts between the commas without a backslash. Raises
    nothing."""
    return len(re.split(r"(?<!\\),", selector)) if isinstance(selector, str) else 0
