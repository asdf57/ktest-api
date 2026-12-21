"""The real-output suite: it calls each public question of ktest-api against real sites.

The contract tests (tests/test_contract.py) prove the rules against fakes. This suite checks that real nodes
and real clusters give the same kinds of answers. Each call must return, or raise an error that its Raises:
section names. A bare Python exception or an error that the docstring does not name is a failure.

The suite calls only the questions of test_contract.CONTRACT. It calls no action. The clients have
Limits(read_only=True): a mistake is refused.

Run it with `make real`. The sites come from tests/real/sites.local.yaml (git ignores it). The outputs go to
tests/real/out/<site>/ (git ignores it): they can hold secrets. See tests/real/README.md."""

import argparse
import dataclasses
import inspect
import json
import pathlib
import shlex
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Iterator
from typing import Any
from unittest import mock

import public_calls
import test_contract
import yaml

import ktest_api
from ktest_api import _kube, _ssh
from ktest_api.ansible import Ansible
from ktest_api.cri import Container
from ktest_api.device import Device, Mlx
from ktest_api.kubernetes import Kubernetes, Pod
from ktest_api.limits import Limits
from ktest_api.net import Interface
from ktest_api.node import KernelCmdline, Node, Nodes
from ktest_api.platform import Platform
from ktest_api.shields import Shields

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent.parent
SITES = HERE / "sites.local.yaml"
OUT = HERE / "out"

HOWTO = """No sites: {} does not exist.
Copy tests/real/sites.example.yaml to tests/real/sites.local.yaml, and write your sites in it.
git ignores the file. See tests/real/README.md."""

# The classes of other systems. A site file has no URL for them: the suite does not call them.
OTHER_SYSTEMS = frozenset({"Osb", "Concourse", "Image", "Repository", "Package"})

# The classes and methods that the suite calls one time for each node. It calls the others one time for
# each site.
NODE_CLASSES = frozenset(
    {
        "Node",
        "NodeJournal",
        "Systemd",
        "NetNS",
        "Cri",
        "Dpkg",
        "InventoryHost",
        "Interface",
        "Device",
        "Mlx",
        "KernelCmdline",
    }
)
NODE_METHODS = frozenset(
    {"Kubernetes.node", "Kubernetes.usage", "Kubernetes.kubelet_config", "Nodes.get", "Nodes.others", "Platform.node"}
)

# The calls with other arguments, in addition to the call of each question: (label, method, arguments).
VARIANTS: list[tuple[str, str, dict[str, Any]]] = [
    ("NodeJournal.entries(match=no match)", "NodeJournal.entries", {"match": "ktest-real-no-such-text", "tail": 10}),
    ("NodeJournal.entries(match=a match)", "NodeJournal.entries", {"match": "systemd", "tail": 10}),
    ("NodeJournal.entries(kernel)", "NodeJournal.entries", {"kernel": True, "tail": 10}),
    ("NodeJournal.entries(boot=-1)", "NodeJournal.entries", {"boot": -1, "tail": 10}),
    ("Node.file(no file)", "Node.file", {"path": "/etc/ktest-real-no-such-file"}),
    ("Node.has_file(no file)", "Node.has_file", {"path": "/etc/ktest-real-no-such-file"}),
    ("Node.real_path(no file)", "Node.real_path", {"path": "/etc/ktest-real-no-such-file"}),
    ("Node.processes(no process)", "Node.processes", {"comm": "ktest-real-none"}),
    ("Systemd.unit(no unit)", "Systemd.unit", {"name": "ktest-real-none.service"}),
    ("Dpkg.package(no package)", "Dpkg.package", {"name": "ktest-real-none"}),
    ("Dpkg.package_of(no owner)", "Dpkg.package_of", {"path": "/etc/hostname"}),
    ("NetNS.interface(no interface)", "NetNS.interface", {"name": "ktestnone0"}),
    ("Cri.containers(running)", "Cri.containers", {"state": "running"}),
    ("Kubernetes.events(warnings_only)", "Kubernetes.events", {"warnings_only": True, "limit": 20}),
]

FAILURES = ("undocumented", "bare")
MAX_RAW = 1_000_000  # the most characters of one stream in a raw file


@dataclasses.dataclass(frozen=True)
class Site:
    """One site of the sites file. See tests/real/sites.example.yaml."""

    name: str
    inventory: str
    ssh_key: str | None = None
    user: str | None = None
    ssh_options: tuple[str, ...] = ()
    kubeconfig: str | None = None
    project_dir: str | None = None
    nodes: tuple[str, ...] = ()
    sudo: bool | None = None
    container: str | None = None
    setup: str = ""
    python: str = "python3"
    notes: str = ""


@dataclasses.dataclass(frozen=True)
class Objects:
    """The objects that the questions take. None: the site or the node has no such object."""

    system_pod: Pod | None = None  # a running pod of kube-system
    pod: Pod | None = None  # a running pod on the node
    container: Container | None = None  # a running container on the node
    interface: Interface | None = None
    device: Device | None = None
    mlx: Mlx | None = None
    cmdline: KernelCmdline | None = None


@dataclasses.dataclass
class Scope:
    """The clients of a site, and the objects of the node that the suite asks about now."""

    site: Site
    limits: Limits
    nodes: Nodes
    k8s: Kubernetes | None
    platform: Platform | None
    node: Node | None = None
    objects: Objects = dataclasses.field(default_factory=Objects)


@dataclasses.dataclass
class Call:
    """One call and its outcome: "ok", "documented" (a documented error), "undocumented" or "bare"."""

    site: str
    node: str
    label: str
    method: str
    args: str
    outcome: str
    type: str
    message: str
    seconds: float
    raw: str


# --- the raw outputs -----------------------------------------------------------------------------------------

CAPTURED: list[str] = []
ORIGINAL_RUN = _ssh.Client.run
ORIGINAL_SEND: Callable[..., tuple[int, bytes]] = vars(_kube.Client)["_send"]  # a private method


def cap(text: str) -> str:
    """The text, cut at MAX_RAW characters. Raises nothing."""
    return text if len(text) <= MAX_RAW else text[:MAX_RAW] + f"\n[cut at {MAX_RAW} characters]\n"


def recorded_run(
    client: Any, deadline: Any, n: Any, cmd: Any, sudo: bool, stdin: Any = "", end_on_node: bool = False
) -> _ssh.Result:
    """_ssh.Client.run, and a record of the command and its output in CAPTURED."""
    res = ORIGINAL_RUN(client, deadline, n, cmd, sudo, stdin, end_on_node)
    text = cmd if isinstance(cmd, str) else shlex.join(cmd)
    CAPTURED.append(
        f"$ {text}\n# node {n.name}, sudo {sudo}, rc {res.rc}, {res.duration:.3f} s\n"
        f"--- stdout\n{cap(res.stdout)}\n--- stderr\n{cap(res.stderr)}\n"
    )
    return res


def recorded_send(client: Any, deadline: Any, method: str, path: str, *args: Any, **kwargs: Any) -> tuple[int, bytes]:
    """_kube.Client._send, and a record of the request and the answer in CAPTURED."""
    code, data = ORIGINAL_SEND(client, deadline, method, path, *args, **kwargs)
    query = args[0] if args else kwargs.get("query")
    CAPTURED.append(f"> {method} {path} {query or ''}\n# HTTP {code}\n{cap(data.decode(errors='replace'))}\n")
    return code, data


# --- the sites -----------------------------------------------------------------------------------------------


def load_sites(path: pathlib.Path) -> list[Site]:
    """The sites of the sites file. Raises KeyError or TypeError for a wrong form."""
    found = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    sites = []
    for entry in found.get("sites") or []:
        values = dict(entry)
        for key in ("ssh_options", "nodes"):
            values[key] = tuple(values.get(key) or ())
        sites.append(Site(**values))
    return sites


def open_scope(site: Site) -> Scope:
    """The clients of the site, with Limits(read_only=True). Raises the errors of Platform and Nodes."""
    limits = Limits(read_only=True, max_seconds=60)
    common: dict[str, Any] = {
        "ssh_key": site.ssh_key,
        "user": site.user,
        "ssh_options": site.ssh_options,
        "project_dir": site.project_dir,
        "limits": limits,
    }
    if site.kubeconfig is None:
        return Scope(site, limits, Nodes(site.inventory, **common), None, None)
    platform = Platform(inventory=site.inventory, kubeconfig=site.kubeconfig, **common)
    return Scope(site, limits, platform.nodes, platform.k8s, platform)


def answer[T](fn: Callable[[], T]) -> T | None:
    """The answer of a question that finds an object for the suite, or None if it fails. The suite calls the
    question again and records the failure. Raises nothing."""
    try:
        return fn()
    except Exception:  # noqa: BLE001  # the call of the question itself records the failure
        return None


def first[T](items: Iterable[T] | None, test: Callable[[T], bool] = lambda _: True) -> T | None:
    """The first item that passes the test, or None. Raises nothing."""
    return next((i for i in items or [] if test(i)), None)


def find_objects(k8s: Kubernetes | None, node: Node | None) -> Objects:
    """The objects that the questions take: a pod of kube-system, and for a node an interface, a device, a
    pod and a container. Raises nothing."""
    system_pods = answer(lambda: k8s.pods(namespace="kube-system")) if k8s else None
    system_pod = first(system_pods, lambda p: p.running and p.name.startswith("coredns")) or first(system_pods)
    if node is None:
        return Objects(system_pod=system_pod)
    interfaces = answer(node.netns.interfaces)
    interface = first(interfaces, lambda i: i.name != "lo" and i.up and bool(i.addresses)) or first(interfaces)
    devices = answer(node.devices)
    device = first(devices, lambda d: d.driver.startswith("mlx")) or first(devices, lambda d: d.bus == "pci")
    pods = answer(lambda: k8s.pods(node=node.name)) if k8s and node.in_cluster else None
    return Objects(
        system_pod=system_pod,
        pod=first(pods, lambda p: p.running),
        container=first(answer(lambda: node.cri.containers(state="running"))),
        interface=interface,
        device=device or first(devices),
        mlx=answer(device.mlx) if device else None,
        cmdline=answer(node.kernel_cmdline),
    )


def receiver(s: Scope, name: str) -> Any:
    """The object of a method, or a str that tells why the site has none. Raises nothing."""
    cls = name.partition(".")[0]
    node = s.node
    by_class: dict[str, Callable[[], Any]] = {
        "Kubernetes": lambda: s.k8s or "the site has no kubeconfig",
        "Shields": lambda: Shields(s.k8s) if s.k8s else "the site has no kubeconfig",
        "Platform": lambda: s.platform or "the site has no kubeconfig",
        "Nodes": lambda: s.nodes,
        "Ansible": lambda: Ansible(s.site.inventory, project_dir=s.site.project_dir, limits=s.limits),
        "Limits": lambda: s.limits,
    }
    if node is not None:
        by_class |= {
            "Node": lambda: node,
            "NodeJournal": lambda: node.journal,
            "Systemd": lambda: node.systemd,
            "NetNS": lambda: node.netns,
            "Cri": lambda: node.cri,
            "Dpkg": lambda: node.dpkg,
            "InventoryHost": lambda: node.inventory,
        }
    if cls in by_class:
        return by_class[cls]()
    found = {
        "Interface": s.objects.interface,
        "Device": s.objects.device,
        "Mlx": s.objects.mlx,
        "KernelCmdline": s.objects.cmdline,
    }.get(cls)
    return found if found is not None else f"the node has no {cls} object"


def method_values(s: Scope, name: str) -> dict[str, Any]:
    """The arguments of a method for this site and node. Each other required parameter takes the value of
    public_calls. Raises nothing."""
    node = s.node.name if s.node else ""
    k8s = s.k8s is not None
    pod, system_pod, container = s.objects.pod, s.objects.system_pod, s.objects.container
    interface, cmdline = s.objects.interface, s.objects.cmdline
    ifname = interface.name if interface else "lo"
    log = {"namespace": system_pod.namespace, "pod": system_pod.name} if system_pod else {}
    cid = container.id if container else "ktest-real-none"
    return {
        "KernelCmdline.get": {"name": next(iter(cmdline.params), "ro") if cmdline else "ro"},
        "KernelCmdline.has": {"name": "ro"},
        "Dpkg.package": {"name": "systemd"},
        "Dpkg.package_of": {"path": "/usr/bin/env"},
        "Dpkg.files": {"name": "systemd"},
        "Dpkg.history": {"package": "systemd"},
        "Nodes.group_vars": {"name": "all"},
        "Nodes.group": {"name": "all"},
        "Nodes.get": {"name": node},
        "Nodes.others": {"node": node},
        "Platform.node": {"name": node},
        "Limits.path_patterns": {"field": "allowed_file_paths"},
        "Limits.path_refusal": {"path": "/etc/os-release", "field": "allowed_file_paths"},
        "Kubernetes.get": {"api_version": "v1", "kind": "Namespace", "name": "kube-system"},
        "Kubernetes.logs": {**log, "tail": 20},
        "Kubernetes.log_lines": {**log, "tail": 20},
        "Kubernetes.list": {"api_version": "v1", "kind": "Namespace"},
        "Kubernetes.pod": {"namespace": log.get("namespace", "kube-system"), "name": log.get("pod", "none")},
        "Kubernetes.events": {"limit": 50},
        "Kubernetes.node": {"node": node},
        "Kubernetes.usage": {"node": node},
        "Kubernetes.kubelet_config": {"node": node},
        "Kubernetes.service_endpoints": {"namespace": "default", "name": "kubernetes"},
        "Kubernetes.workload": {"kind": "Deployment", "name": "coredns", "namespace": "kube-system"},
        "Kubernetes.workloads": {"kind": "Deployment"},
        "Node.sysctl": {"names": ["net.ipv4.ip_forward", "kernel.osrelease"]},
        "Node.file": {"path": "/etc/os-release"},
        "Node.has_file": {"path": "/etc/os-release"},
        "Node.real_path": {"path": "/etc/os-release"},
        "Node.processes": {"comm": "systemd"},
        "Node.certificate": {"path": "/etc/kubernetes/pki/ca.crt" if k8s else "/etc/ssl/certs/ISRG_Root_X1.pem"},
        "NodeJournal.entries": {"tail": 50},
        "NodeJournal.kernel_problems": {"tail": 50},
        "Systemd.unit": {"name": "kubelet.service" if k8s else "systemd-journald.service"},
        "NetNS.interface": {"name": ifname},
        "NetNS.tc": {"ifname": ifname},
        "NetNS.fdb": {"ifname": ifname},
        "NetNS.dns": {"name": "localhost"},
        "Cri.sandbox": {"pod": pod or public_calls.POD},
        "Cri.status": {"container": cid},
        "Cri.inspect": {"item": cid},
        "Cri.logs": {"container": cid, "tail": 20},
        "Cri.log_lines": {"container": cid, "tail": 20},
    }.get(name, {})


def arguments(s: Scope, name: str, given: dict[str, Any]) -> dict[str, Any]:
    """The keyword arguments of a call. Raises KeyError if no table has a value for a required parameter."""
    args = {**method_values(s, name), **given}
    params = {p.name: p for p in public_calls.parameters(name)}
    for p in params.values():
        if p.name not in args and p.default is inspect.Parameter.empty:
            args[p.name] = public_calls.valid(name, p.name)
    if s.site.sudo is False and "sudo" in params:
        args["sudo"] = False
    return args


def invoke(obj: Any, name: str, args: dict[str, Any]) -> Any:
    """Call the method of the object. A generator and log lines run to their end. Raises what the method
    raises."""
    attr = name.partition(".")[2]
    if isinstance(vars(type(obj)).get(attr), property):
        return getattr(obj, attr)
    result = getattr(obj, attr)(**args)
    return list(result) if isinstance(result, Iterator) else test_contract.consume(result)


def judge(name: str, error: BaseException | None) -> str:
    """The outcome of a call: "ok", "documented", "undocumented" or "bare". Raises nothing."""
    if error is None:
        return "ok"
    if not isinstance(error, ktest_api.Error):
        return "bare"
    return "documented" if test_contract.documented(name, type(error)) else "undocumented"


def describe(value: Any) -> str:
    """The type of an answer, with its length for a collection. Raises nothing."""
    kind = str(type(value).__name__)
    if isinstance(value, (list, dict, tuple, set, str, bytes)):
        return f"{kind}[{len(value)}]"
    return kind


def show(args: dict[str, Any]) -> str:
    """The arguments of a call, short. Raises nothing."""
    parts = []
    for key, value in args.items():
        text = f"Pod({value.namespace}/{value.name})" if isinstance(value, Pod) else repr(value)
        parts.append(f"{key}={text[:60]}")
    return ", ".join(parts)


def call_one(s: Scope, label: str, name: str, given: dict[str, Any], raw_dir: pathlib.Path, index: int) -> Call:
    """Call one question and record its outcome and its raw outputs. Raises KeyboardInterrupt only."""
    node = s.node.name if s.node else ""
    obj = receiver(s, name)
    if isinstance(obj, str):
        return Call(s.site.name, node, label, name, "", "skipped", "", obj, 0.0, "")
    args = arguments(s, name, given)
    CAPTURED.clear()
    error: BaseException | None = None
    value: Any = None
    start = time.monotonic()
    try:
        value = invoke(obj, name, args)
    except Exception as e:  # noqa: BLE001  # the suite judges each exception
        error = e
    seconds = time.monotonic() - start
    outcome = judge(name, error)
    raw = ""
    if CAPTURED:
        raw = f"{index:04d}-{node or 'site'}-{label}.txt".replace("/", "_").replace(" ", "_")
        (raw_dir / raw).write_text("".join(CAPTURED), encoding="utf-8")
    if error is None:
        return Call(s.site.name, node, label, name, show(args), outcome, describe(value), "", seconds, raw)
    message = f"{error}".replace("\n", " | ")[:500]
    return Call(s.site.name, node, label, name, show(args), outcome, type(error).__name__, message, seconds, raw)


def questions() -> list[str]:
    """The questions of CONTRACT, without the clients of other systems. Raises AssertionError if one of
    them is an action."""
    found = [n for n, e in test_contract.CONTRACT.items() if e.kind == "question"]
    actions = {n for n, e in test_contract.CONTRACT.items() if e.kind == "action"} | set(
        test_contract.NOT_WRITE_ACTIONS
    )
    assert not set(found) & actions, f"actions in the list of the questions: {set(found) & actions}"
    return [n for n in found if n.partition(".")[0] not in OTHER_SYSTEMS]


def plan(s: Scope) -> list[tuple[str, str, dict[str, Any]]]:
    """The calls of the site or of the node of the scope: (label, method, arguments). Raises nothing."""
    calls = [(n, n, {}) for n in questions()] + VARIANTS
    per_node = [c for c in calls if c[1].partition(".")[0] in NODE_CLASSES or c[1] in NODE_METHODS]
    if s.node is None:
        return [c for c in calls if c not in per_node]
    if not s.node.in_cluster:
        per_node = [c for c in per_node if c[1] not in NODE_METHODS - {"Nodes.get", "Nodes.others"}]
    return per_node


def run_site(site: Site, out: pathlib.Path) -> list[Call]:
    """Call each question on the site, and write calls.json, summary.md and the raw outputs in out. Raises
    KeyboardInterrupt only."""
    raw_dir = out / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    for old in raw_dir.iterdir():
        old.unlink()
    start = time.monotonic()
    calls: list[Call] = []
    with mock.patch.object(_ssh.Client, "run", recorded_run), mock.patch.object(_kube.Client, "_send", recorded_send):
        try:
            s = open_scope(site)
        except ktest_api.Error as e:
            calls.append(Call(site.name, "", "open", "Platform()", "", "site", type(e).__name__, str(e), 0.0, ""))
            write_site(out, site, calls, time.monotonic() - start)
            return calls
        scopes = [
            None,
            *[n for n in s.nodes if not site.nodes or n.inventory_name in site.nodes or n.name in site.nodes],
        ]
        for node in scopes:
            s.node = node
            s.objects = find_objects(s.k8s, node)
            for label, name, given in plan(s):
                call = call_one(s, label, name, given, raw_dir, len(calls))
                calls.append(call)
                print(f"{site.name} {call.node or '-'} {label}: {call.outcome} {call.type} ({call.seconds:.2f} s)")
    write_site(out, site, calls, time.monotonic() - start)
    return calls


# --- the reports ---------------------------------------------------------------------------------------------


def cell(text: str) -> str:
    """The text for a cell of a Markdown table. Raises nothing."""
    return text.replace("|", "\\|").replace("\n", " ")


def counts(calls: list[Call]) -> dict[str, int]:
    """The count of the calls by outcome. Raises nothing."""
    found: dict[str, int] = {}
    for c in calls:
        found[c.outcome] = found.get(c.outcome, 0) + 1
    return found


def write_site(out: pathlib.Path, site: Site, calls: list[Call], seconds: float) -> None:
    """Write calls.json and summary.md of a site. Raises OSError."""
    data = {"site": site.name, "notes": site.notes, "seconds": seconds, "calls": [dataclasses.asdict(c) for c in calls]}
    (out / "calls.json").write_text(json.dumps(data, indent=1), encoding="utf-8")
    lines = [
        f"# {site.name}",
        "",
        site.notes,
        "",
        f"{len(calls)} calls in {seconds:.1f} s: {counts(calls)}",
        "",
        "| node | call | arguments | outcome | answer or error | s | message | raw |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for c in sorted(calls, key=lambda c: (c.outcome not in FAILURES, c.outcome != "documented")):
        row = [c.node, c.label, c.args[:80], c.outcome, c.type, f"{c.seconds:.2f}", c.message[:200], c.raw]
        lines.append("| " + " | ".join(cell(x) for x in row) + " |")
    (out / "summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def write_cross_site(out: pathlib.Path) -> None:
    """Write cross-site.md: the outcome of each call on each site, side by side. Raises OSError."""
    sites: dict[str, dict[str, set[str]]] = {}
    for path in sorted(out.glob("*/calls.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        found = sites.setdefault(data["site"], {})
        for c in data["calls"]:
            mark = c["outcome"] if c["outcome"] in ("ok", "skipped") else f"{c['outcome']}:{c['type']}"
            found.setdefault(c["label"], set()).add(mark)
    names = sorted(sites)
    labels = sorted({label for found in sites.values() for label in found})
    lines = [
        "# The outcome of each call on each site",
        "",
        "A cell has each outcome of the call on the nodes of the site.",
        "",
        "| call | " + " | ".join(names) + " |",
        "|---" * (len(names) + 1) + "|",
    ]
    for label in labels:
        row = [" ".join(sorted(sites[n].get(label, {"-"}))) for n in names]
        lines.append(f"| {cell(label)} | " + " | ".join(cell(x) for x in row) + " |")
    (out / "cross-site.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


# --- a site in a container ----------------------------------------------------------------------------------


def docker(container: str, *argv: str, data: bytes | None = None) -> bytes:
    """Run a command in the container. Returns its stdout. Raises CalledProcessError if it fails."""
    done = subprocess.run(["docker", "exec", "-i", container, *argv], input=data, capture_output=True, check=True)
    return done.stdout


def pack() -> bytes:
    """A tar of src, tests and docs (test_contract reads docs), without the local sites, the outputs and the
    caches. Raises CalledProcessError."""
    excludes = [
        "--exclude=tests/real/out",
        "--exclude=tests/real/sites.local.yaml",
        "--exclude=__pycache__",
        "--exclude=.pytest_cache",
    ]
    argv = ["tar", "-C", str(ROOT), *excludes, "-cf", "-", "src", "tests", "docs"]
    return subprocess.run(argv, capture_output=True, check=True).stdout


def run_in_container(site: Site, sites: pathlib.Path, out: pathlib.Path) -> int:
    """Copy the suite into a temporary directory of the container, run the site there, copy its outputs to
    out/<site>, and remove the directory. Returns the exit code of the run. Raises CalledProcessError if
    docker fails."""
    assert site.container is not None
    container = site.container
    tmp = docker(container, "mktemp", "-d", "/tmp/ktest-real.XXXXXX").decode().strip()
    try:
        docker(container, "mkdir", f"{tmp}/out")
        docker(container, "tar", "-C", tmp, "-xf", "-", data=pack())
        docker(container, "sh", "-c", f"cat > {shlex.quote(tmp)}/sites.yaml", data=sites.read_bytes())
        inner = (
            f"cd {shlex.quote(tmp)} && PYTHONPATH=src:tests:tests/real {site.python} tests/real/run.py "
            f"--inside --sites sites.yaml --out out --site {shlex.quote(site.name)}"
        )
        command = f"{site.setup}; {inner}" if site.setup else inner
        rc = subprocess.run(["docker", "exec", container, "bash", "-c", command], check=False).returncode
        found = docker(container, "tar", "-C", f"{tmp}/out", "-cf", "-", ".")
        out.mkdir(parents=True, exist_ok=True)
        subprocess.run(["tar", "-C", str(out), "-xf", "-"], input=found, check=True)
        return rc
    finally:
        docker(container, "rm", "-rf", tmp)


# --- main ----------------------------------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    """Run the suite. Returns 1 if a call fails on a site, else 0. Without a sites file, it tells how to
    make one and returns 0. Raises KeyboardInterrupt."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--sites", type=pathlib.Path, default=SITES, help="the sites file")
    parser.add_argument("--site", action="append", default=[], help="run only this site (repeat for more)")
    parser.add_argument("--out", type=pathlib.Path, default=OUT, help="the output directory")
    parser.add_argument("--inside", action="store_true", help="run here, also for a site with a container")
    args = parser.parse_args(argv)
    if not args.sites.exists():
        print(HOWTO.format(args.sites))
        return 0
    rc = 0
    for site in load_sites(args.sites):
        if args.site and site.name not in args.site:
            continue
        start = time.monotonic()
        if site.container and not args.inside:
            site_rc = run_in_container(site, args.sites, args.out)
        else:
            calls = run_site(site, args.out / site.name)
            site_rc = 1 if any(c.outcome in FAILURES + ("site",) for c in calls) else 0
            print(f"{site.name}: {len(calls)} calls, {counts(calls)}")
        print(f"{site.name}: done in {time.monotonic() - start:.1f} s, exit code {site_rc}")
        rc = rc or site_rc
    if not args.inside:
        write_cross_site(args.out)
        print(f"The reports are in {args.out}: <site>/summary.md and cross-site.md")
    return rc


if __name__ == "__main__":
    sys.exit(main())
