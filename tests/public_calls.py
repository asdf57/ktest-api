"""A valid call of each public method, and a fake site that stops at the first call that goes out. The behavior
contract tests (test_types.py, test_limits.py, test_wait.py, test_contract.py) find the methods and their
parameters by introspection, and make the calls here.

A call goes out when it runs a node command, sends a Kubernetes or an HTTP request, or starts a local
process. The fake records it and raises Reached. Thus a test can tell:
- the call refuses a value before anything goes out: TypeError, InvalidValue or Refused, and no record;
- the call accepts a value: it goes on to its first call (Reached), or it returns.

A method gets its object from RECEIVERS (by the name of its class), and the values of its required parameters
from VALUES (by the name of the parameter), or from OVERRIDES (by the name of the method)."""

import collections.abc
import contextlib
import dataclasses
import datetime
import importlib
import inspect
import pkgutil
import types
import typing
from collections.abc import Callable, Iterator
from typing import Any, override
from unittest import mock

import httpx
from _fake import Fake, fake_platform
from test_docs import public_functions

import ktest_api
from ktest_api import Ansible, Duration, Handle, Items, Journal, Limits, Node, NodeGroup, Platform, Pod, Result
from ktest_api._inventory import Node as SiteNode
from ktest_api.concourse import Concourse, LogLines
from ktest_api.deb import Package, Repository
from ktest_api.device import Device, Mlx
from ktest_api.kubernetes import K8sNode, Workload
from ktest_api.net import Interface, ProbeResult, TcState
from ktest_api.node import parse_cmdline
from ktest_api.osb import Osb
from ktest_api.registry import Image
from ktest_api.shields import Shields
from ktest_api.systemd import BootTimeline


class Reached(BaseException):  # noqa: N818  # a stop signal of the fake, not an error: no except Exception catches it
    """The call goes out: the fake stops it here."""


class StopFake(Fake):
    """A Fake that records each call and raises Reached. The list of the nodes is not a call: it answers it.
    With stop=False, it gives the default answer of the fake client in place of Reached: an empty answer."""

    def __init__(self, stop: bool = True) -> None:
        super().__init__()
        self.stop = stop

    @override
    def handle(self, method: str, default: Any = None, **params: Any) -> Any:
        if method == "node_list":
            return [SiteNode("w1", "10.0.0.1", in_cluster=True)]
        self.calls.append((method, dict(params)))
        if self.stop:
            raise Reached(method)
        if method == "k8s_get":  # the object is there: the method goes on
            meta = {"name": params.get("name"), "namespace": params.get("namespace")}
            return {"apiVersion": params.get("api_version"), "kind": params.get("kind"), "metadata": meta}
        return default


@dataclasses.dataclass
class Site:
    """The objects of one call. Each client has the same limits."""

    fake: StopFake
    platform: Platform
    node: Node
    limits: Limits


POD = Pod.from_raw({"metadata": {"name": "web", "namespace": "ns", "uid": "u"}, "spec": {"nodeName": "w1"}})
POD_OBJ = {"metadata": {"name": "web", "namespace": "ns", "uid": "u"}, "spec": {"nodeName": "w1"}, "status": {}}
NODE_OBJ = {"metadata": {"name": "w1"}, "spec": {}, "status": {}}
DEPLOY = {"kind": "Deployment", "metadata": {"name": "web", "namespace": "ns"}, "spec": {"replicas": 1}}


def device(s: Site) -> Device:
    """A PF of w1. Nothing runs."""
    return Device(s.node, "0000:3b:00.0", "pci", "mlx5_core", "pf", 0)


def interface(s: Site) -> Interface:
    """The interface eth0 of w1. Nothing runs."""
    return Interface("eth0", "", None, 1500, True, [], "", None, s.node.netns)


def tc_state(s: Site) -> TcState:
    """A TcState of eth0 with no qdisc and no filter. Nothing runs."""
    return TcState(s.node.netns, "eth0", [], {"ingress": [], "egress": []})


# The object of each class, from the site. A classmethod and a staticmethod use the class.
RECEIVERS: dict[str, Callable[[Site], Any]] = {
    "BootTimeline": lambda _: BootTimeline("b1", 10.0, None, None, {}, [], {}, {}),
    "Handle": lambda _: Handle(),
    "Items": lambda _: Items([]),
    "Journal": lambda _: Journal(),
    "KernelCmdline": lambda _: parse_cmdline("ro"),
    "NodeGroup": lambda s: NodeGroup([s.node]),
    "Ansible": lambda s: Ansible("/nonexistent/hosts.yaml", limits=s.limits),
    "Concourse": lambda _: Concourse("http://ci.test", "user", "password"),
    "Cri": lambda s: s.node.cri,
    "Device": device,
    "Dpkg": lambda s: s.node.dpkg,
    "Image": lambda _: Image("localhost/tool:1"),
    "LogLines": lambda _: LogLines(httpx.Response(200, text="event: end\ndata: \n\n"), 5.0),
    "Interface": interface,
    "K8sNode": lambda _: K8sNode.from_raw(NODE_OBJ),
    "Kubernetes": lambda s: s.platform.k8s,
    "Limits": lambda s: s.limits,
    "Mlx": lambda s: Mlx(s.node, "0000:3b:00.0"),
    "NetNS": lambda s: s.node.netns,
    "Node": lambda s: s.node,
    "NodeJournal": lambda s: s.node.journal,
    "Nodes": lambda s: s.platform.nodes,
    "Osb": lambda _: Osb("http://osb.test"),
    "Package": lambda _: Package("http://apt.test/tool.deb"),
    "Platform": lambda s: s.platform,
    "Pod": lambda _: POD,
    "Probe": lambda s: s.node.netns.probe("10.0.0.2"),
    "ProbeResult": lambda s: ProbeResult(s.node.netns.probe("10.0.0.2")),
    "Repository": lambda _: Repository("http://apt.test/debian", "stable", "main"),
    "Result": lambda _: Result(0, "{}", "", 0.0),
    "Shields": lambda s: Shields(s.platform.k8s),
    "Systemd": lambda s: s.node.systemd,
    "TcState": tc_state,
    "Wait": lambda s: s.platform.wait,
    "Workload": lambda _: Workload.from_raw(DEPLOY),
}

# A valid value of each required parameter, by its name.
VALUES: dict[str, Any] = {
    "annotations": {"a": "b"},
    "api_version": "v1",
    "argv": ["true"],
    "below": 5,
    "build": 1,
    "cidr": "10.0.0.5/24",
    "cmd": "true",
    "comm": "kubelet",
    "container": "c1",
    "content": b"x",
    "count": 2,
    "dest": "/nonexistent/ktest-calls/out",
    "destination": "10.0.0.2",
    "direction": "ingress",
    "end": 2.0,
    "field": "allowed_file_paths",
    "fn": lambda *_: True,
    "events": httpx.Response(200, text="event: end\ndata: \n\n"),
    "value": "1s",
    "version": "1.0",
    "vlan_id": 100,
    "ifname": "eth0",
    "image": "registry.k8s.io/pause:3.10",
    "index": 0,
    "item": "c1",
    "job": "j",
    "kind": "Pod",
    "labels": {"a": "b"},
    "local": "/nonexistent/ktest-calls/out",
    "manifest": {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": "demo"}},
    "max_below_ms": 10,
    "mtu": 1500,
    "n": 3,
    "name": "web",
    "names": ["net.ipv4.ip_forward"],
    "namespace": "ns",
    "node": "w1",
    "object_name": "web",
    "label_selector": "app=web",
    "field_selector": "a=b",
    "obj": {},
    "on": True,
    "old_boot_id": "b0",
    "parent": "eth0",
    "patch": {"metadata": {}},
    "path": "/etc/x.conf",
    "pipeline": "p",
    "play": __file__,  # a file that exists
    "inventory": "/nonexistent/hosts.yaml",
    "up": True,
    "url": "http://ci.test",
    "username": "user",
    "password": "password",
    "source": "http://apt.test/tool.deb",
    "k8s": None,  # None: the Kubernetes client of the site (arguments())
    "spec": SiteNode("w2", "10.0.0.2"),
    "pod": "web",
    "remote": "/var/log/pods",
    "replicas": 1,
    "sandbox": "s1",
    "start": 1.0,
    "table": "nat",
}

# The values of a method that differ from VALUES.
OVERRIDES: dict[str, dict[str, Any]] = {
    "Cri.sandbox": {"pod": POD},
    "Platform.pod_netns": {"pod": POD},
    "Osb.entry": {"node": None},  # None: the node of the site (node_values())
    "Osb.cold_boot": {"node": None},
    "Kubernetes.scale": {"kind": "Deployment"},
    "Kubernetes.rollout_restart": {"kind": "Deployment"},
    "Kubernetes.workload": {"kind": "Deployment"},
    "Kubernetes.workloads": {"kind": "Deployment"},
    "Dpkg.package": {"name": "kubelet"},
    "Dpkg.files": {"name": "kubelet"},
    "Systemd.unit": {"name": "kubelet.service"},
    "Nodes.get": {"name": "w1"},
    "Platform.node": {"name": "w1"},
    "KernelCmdline.get": {"name": "ro"},
    "KernelCmdline.has": {"name": "ro"},
    "TcState.expect_qdisc": {"kind": "fq_codel"},
    "TcState.expect_filter": {"kind": "flower"},
    "Pod.from_raw": {"obj": POD_OBJ},
    "K8sNode.from_raw": {"obj": NODE_OBJ},
    "Workload.from_raw": {"obj": DEPLOY},
    "Event.from_raw": {"obj": {"metadata": {"name": "e", "namespace": "ns"}, "type": "Normal"}},
    "NodeUsage.from_raw": {"obj": {"node": {"nodeName": "w1"}, "pods": []}},
    "KubeletConfig.from_raw": {"node": "w1", "obj": {"kubeletconfig": {}}},
    "ServiceEndpoints.from_raw": {"service": {"metadata": {"name": "web", "namespace": "ns"}}, "slices": []},
    "Health.from_raw": {"ready": True, "readyz": "[+]ping ok\n", "live": True, "livez": "[+]ping ok\n"},
    "NftRuleset.from_raw": {"obj": {"nftables": []}},
    "LogLines()": {"timeout": 5.0},
    "Build.from_raw": {"obj": {"id": 1, "name": "1", "status": "succeeded"}},
    "Shield.from_raw": {"obj": {"metadata": {"name": "s", "namespace": "ns"}, "spec": {}}},
}


# The objects of the site that a required parameter takes: VALUES or OVERRIDES give None for them.
SITE_OBJECTS: dict[str, Callable[[Site], Any]] = {"node": lambda s: s.node, "k8s": lambda s: s.platform.k8s}


def site(limits: Limits | None = None, stop: bool = True) -> Site:
    """A fake site whose clients have the limits (default: none). stop: see StopFake. Raises nothing."""
    limits = limits or Limits()
    fake = StopFake(stop)
    platform = fake_platform(fake, limits)
    node = platform.node("w1")
    assert node is not None
    return Site(fake, platform, node, limits)


def function(name: str) -> Callable[..., Any]:
    """The public function of the name, for example "Node.file", or the constructor of a class, for example
    "Concourse()". Raises StopIteration if there is none."""
    if name.endswith("()"):
        return vars(_class(name[:-2], "__init__"))["__init__"]
    return next(fn for n, fn, _ in public_functions() if n == name)


def public_names() -> list[str]:
    """The names of the public functions, methods and properties (test_docs.public_functions). Raises
    nothing."""
    return [n for n, _, _ in public_functions()]


def constructors() -> list[str]:
    """The names of the constructors that a public class defines itself, for example "Concourse()". A
    dataclass has a generated constructor: it is not in the list. Raises nothing."""
    return [f"{c.__name__}()" for c in _classes() if "__init__" in vars(c) and not dataclasses.is_dataclass(c)]


def _class(name: str, attr: str) -> type:
    """The public class of the name that defines the attribute: two modules can have a class of one name
    (cri.Image and registry.Image). Raises StopIteration if there is none."""
    ctor = attr == "__init__"
    return next(
        c for c in _classes() if c.__name__ == name and attr in vars(c) and not (ctor and dataclasses.is_dataclass(c))
    )


def parameters(name: str) -> list[inspect.Parameter]:
    """The parameters of a public function, without self and cls. Raises nothing."""
    params = list(inspect.signature(function(name)).parameters.values())
    return [p for p in params if p.name not in ("self", "cls")]


def hints(name: str) -> dict[str, Any]:
    """The types of the parameters of a public function, from its annotations. Raises nothing."""
    fn = function(name)
    module = inspect.getmodule(fn)
    names = {**vars(ktest_api), **(vars(module) if module else {}), "Duration": Duration}
    return typing.get_type_hints(fn, globalns=names)


def valid(name: str, param: str) -> Any:
    """The valid value of a parameter of a method. Raises KeyError if the tables have none."""
    found = OVERRIDES.get(name, {})
    return found[param] if param in found else VALUES[param]


def arguments(s: Site, name: str, given: dict[str, Any]) -> dict[str, Any]:
    """The keyword arguments of a call: the given values, and a valid value for each other required parameter.
    Raises KeyError if the tables have no value for a required parameter."""
    args: dict[str, Any] = {}
    for p in parameters(name):
        if p.name in given:
            args[p.name] = given[p.name]
        elif p.default is inspect.Parameter.empty:
            value = valid(name, p.name)
            args[p.name] = SITE_OBJECTS[p.name](s) if value is None else value
    return args


def receiver(s: Site, name: str) -> Any:
    """The object of a method: a class for a classmethod or a staticmethod. Raises KeyError if RECEIVERS has
    no entry for the class."""
    if "." not in name and not name.endswith("()"):
        return ktest_api
    cls_name, _, attr = name.partition(".")
    cls = _class(cls_name.removesuffix("()"), attr or "__init__")
    if name.endswith("()") or isinstance(vars(cls).get(attr), (classmethod, staticmethod)):
        return cls
    return RECEIVERS[cls_name](s)


def invoke(s: Site, name: str, given: dict[str, Any]) -> Any:
    """Call a public method with the given values, and valid values for its other required parameters. A
    generator runs to its end. Returns the result. Raises what the method raises, or Reached."""
    obj = receiver(s, name)
    if name.endswith("()"):
        return obj(**arguments(s, name, given))
    attr = name.partition(".")[2] or name
    if isinstance(vars(type(obj)).get(attr), property):
        return getattr(obj, attr)
    result = getattr(obj, attr)(**arguments(s, name, given))
    return list(result) if isinstance(result, Iterator) else result


@dataclasses.dataclass(frozen=True)
class Outcome:
    """What one call did: the exception (None if it returned), and the calls that went out."""

    error: BaseException | None
    calls: list[tuple[str, dict[str, Any]]]

    @property
    def reached(self) -> bool:
        """Tells if the call went out. Raises nothing."""
        return isinstance(self.error, Reached)


def attempt(name: str, given: dict[str, Any], limits: Limits | None = None, stop: bool = True) -> Outcome:
    """Call a public method against a fresh fake site, and stop at its first call that goes out. With
    stop=False, each call gets an empty answer, and the method goes on. Raises nothing: the Outcome holds the
    exception."""
    s = site(limits, stop)
    error: BaseException | None = None
    with contextlib.ExitStack() as stack:
        for patch in _stops(s.fake):
            stack.enter_context(patch)
        try:
            invoke(s, name, given)
        except (Exception, Reached) as e:  # noqa: BLE001  # the test judges each exception
            error = e
    return Outcome(error, list(s.fake.calls))


def _stops(fake: StopFake) -> list[Any]:
    """The patches that stop the calls that do not go through the fake clients: HTTP, local processes.
    Raises nothing."""
    transport = httpx.MockTransport(lambda r: fake.handle("http", verb=r.method, path=str(r.url)))
    process = lambda *args, **_: fake.handle("process", argv=args[1] if len(args) > 1 else args)  # noqa: E731
    return [
        mock.patch("ktest_api._http.client", lambda *_a, **_k: httpx.Client(transport=transport)),
        mock.patch("ktest_api.ansible.run_command", process),
        mock.patch("ktest_api.ansible.shutil.which", return_value="/usr/bin/ansible-playbook"),
        mock.patch("ktest_api.osb.subprocess.run", lambda *a, **_: fake.handle("process", argv=a)),
        mock.patch("ktest_api._inventory.subprocess.run", lambda *a, **_: fake.handle("process", argv=a)),
    ]


# --- the kinds of the parameters ---------------------------------------------------------------------------


def kind_of(name: str, param: str) -> str:
    """The kind of a parameter, from its type: "bool", "count" (an int), "number" (a float), "datetime",
    "mapping", "texts" (a list of str), "function", "duration" (str | int | float), "filter" (a str whose
    default is None), or "" for each other kind. Raises nothing."""
    hint = hints(name).get(param)
    default = next(p.default for p in parameters(name) if p.name == param)
    plain = [a for a in (typing.get_args(hint) if _is_union(hint) else (hint,)) if a is not type(None)]
    if set(plain) == {str, int, float}:
        return "duration"
    if str in plain and default is None and not {bytes, int, float} & set(plain):
        return "filter"  # also Node | str | None: a node or its name
    if len(plain) != 1:
        return ""
    one = plain[0]
    origin = typing.get_origin(one) or one
    if one is str:
        return ""
    if origin in (dict, collections.abc.Mapping):
        return "mapping"
    if origin in (list, collections.abc.Sequence):
        return "texts" if typing.get_args(one) == (str,) else ""
    return SIMPLE_KINDS.get(origin, "")


# The kind of a parameter of one plain type.
SIMPLE_KINDS: dict[Any, str] = {
    bool: "bool",
    int: "count",
    float: "number",
    datetime.datetime: "datetime",
    collections.abc.Callable: "function",
}


def _is_union(hint: Any) -> bool:
    """Tells if a type is a union (X | Y). Raises nothing."""
    return typing.get_origin(hint) in (typing.Union, types.UnionType)


def accepts_none(name: str, param: str) -> bool:
    """Tells if the type of a parameter has None. Raises nothing."""
    hint = hints(name).get(param)
    return _is_union(hint) and type(None) in typing.get_args(hint)


def _classes() -> list[type]:
    """The public classes of ktest_api (test_docs.public_classes). Raises nothing."""
    import test_docs  # noqa: PLC0415  # a late import keeps the order of the imports of the test modules

    return list(test_docs.public_classes())


def public_modules() -> list[types.ModuleType]:
    """The public modules of ktest_api. Raises nothing."""
    found = [ktest_api]
    for info in pkgutil.iter_modules(ktest_api.__path__):
        if not info.name.startswith("_"):
            found.append(importlib.import_module(f"ktest_api.{info.name}"))
    return found
