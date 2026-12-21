"""Fake clients for the tests of the objects. The SSH client, the Kubernetes client and the Ansible
runner of a Platform send their calls to plain Python functions. Each call has a name (for example
"exec" or "k8s_get") and keyword parameters."""

# ruff: noqa: SLF001  # the fake platform sets the clients of the objects

import threading
import unittest
from collections.abc import Callable
from typing import Any, TypeAlias, override

from ktest_api import Ansible, Items, Kubernetes, Limits, Node, Nodes, Platform, Result, Wait
from ktest_api._kube import ListOptions, Ref
from ktest_api._proc import Deadline
from ktest_api._ssh import Result as SSHResult
from ktest_api.errors import KubeNotFound

Handler: TypeAlias = Callable[..., Any]


class Fake:
    """Answers each call by name, with the answer that the test set, or with `default`. Records the calls."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.answers: dict[str, Handler] = {}

    def handle(self, method: str, default: Any = None, **params: Any) -> Any:
        self.calls.append((method, dict(params)))
        handler = self.answers.get(method)
        return handler(**params) if handler else default


class FakeSSH:
    """The SSH client: "exec" (node, cmd, sudo, stdin) and "boot_id" (node)."""

    def __init__(self, fake: Fake) -> None:
        self.fake = fake

    def run(
        self,
        _deadline: Deadline,
        n: Any,
        cmd: str | list[str],
        sudo: bool,
        stdin: str | bytes = "",
        end_on_node: bool = False,
    ) -> SSHResult:
        del end_on_node  # the fake has no deadline
        r = self.fake.handle("exec", Result(0, "", "", 0.0), node=n.name, cmd=cmd, sudo=sudo, stdin=stdin or None)
        return SSHResult(r.rc, r.stdout, r.stderr, r.duration, r.stdout.encode())

    def boot_id(self, _deadline: Deadline, n: Any) -> str:
        return str(self.fake.handle("boot_id", "boot-1", node=n.name))

    def close_masters(self) -> None:
        pass


class FakeKube:
    """The Kubernetes client: "k8s_get", "k8s_list", "k8s_apply", "k8s_patch", "k8s_delete", "k8s_logs",
    "k8s_node_proxy", "k8s_health", "k8s_version"."""

    host = "https://fake"

    def __init__(self, fake: Fake, limits: Limits) -> None:
        self.fake = fake
        self.limits = limits

    def ref_of(self, _deadline: Deadline, obj: dict[str, Any]) -> Ref:
        meta = obj.get("metadata") or {}
        return Ref(obj.get("apiVersion", "v1"), obj.get("kind", ""), meta.get("name", ""), meta.get("namespace", ""))

    def get(self, _deadline: Deadline, ref: Ref) -> Any:
        return self.fake.handle("k8s_get", None, **_ref(ref))

    def list(self, _deadline: Deadline, o: ListOptions) -> Any:
        """The answer of "k8s_list": Items, or a list that becomes Items with truncated False."""
        found = self.fake.handle(
            "k8s_list",
            [],
            api_version=o.api_version,
            kind=o.kind,
            namespace=o.namespace or None,
            all_namespaces=o.all_namespaces,
            label_selector=o.label_selector or None,
            field_selector=o.field_selector or None,
        )
        return found if isinstance(found, Items) else Items(found)

    def apply(self, _deadline: Deadline, obj: dict[str, Any]) -> None:
        self.fake.handle("k8s_apply", obj=obj)

    def patch(self, _deadline: Deadline, ref: Ref, patch_type: str, patch: Any) -> None:
        self.fake.handle("k8s_patch", **_ref(ref), type=patch_type, patch=patch)

    def delete(self, _deadline: Deadline, ref: Ref, wait: float, _progress: Any = None) -> None:
        self.fake.handle("k8s_delete", **_ref(ref), wait=wait)

    def node_proxy(self, _deadline: Deadline, node: str, path: str) -> Any:
        """The answer of "k8s_node_proxy": the answer of the kubelet. None gives a 404, as for a node that is not
        there."""
        found = self.fake.handle("k8s_node_proxy", None, node=node, path=path)
        if found is None:
            raise KubeNotFound(404, "NotFound", f'nodes "{node}" not found')
        return found

    def health(self, _deadline: Deadline, endpoint: str) -> tuple[bool, str]:
        """The answer of "k8s_health": (True for 200, the text). The default is a healthy API server."""
        ready, text = self.fake.handle(
            "k8s_health", (True, f"[+]ping ok\n{endpoint} check passed\n"), endpoint=endpoint
        )
        return bool(ready), str(text)

    def server_version(self, _deadline: Deadline) -> str:
        return str(self.fake.handle("k8s_version", "v1.31.0"))

    def pod_log(self, _deadline: Deadline, namespace: str, pod: str, query: dict[str, str]) -> tuple[bytes, bool]:
        params = {
            "namespace": namespace,
            "pod": pod,
            "container": query.get("container"),
            "tail": int(query["tailLines"]) if "tailLines" in query else None,
            "previous": query.get("previous") == "true",
        }
        for key, name in (("timestamps", "timestamps"), ("sinceTime", "since"), ("limitBytes", "max_bytes")):
            if key in query:  # only when the call gives it: the older tests check the exact params
                params[name] = query[key]
        text = self.fake.handle("k8s_logs", "", **params)
        if text is None:
            raise KubeNotFound(404, "NotFound", f"pods {params['pod']} not found")
        data = str(text).encode()
        limit = int(query["limitBytes"]) if "limitBytes" in query else len(data)
        return data[:limit], len(data) > limit


class FakeRunner:
    """The Ansible runner: "inventory" and "group_vars"."""

    def __init__(self, fake: Fake) -> None:
        self.fake = fake

    def inventory(self) -> Any:
        return self.fake.handle("inventory", {})

    def group_vars(self) -> Any:
        return self.fake.handle("group_vars", {})


def _ref(ref: Ref) -> dict[str, Any]:
    return {"api_version": ref.api_version, "kind": ref.kind, "name": ref.name, "namespace": ref.namespace or None}


def fake_platform(fake: Fake, limits: Limits | None = None, ssh: type[FakeSSH] = FakeSSH) -> Platform:
    """A Platform whose clients are the fakes. Its nodes come from the answer of "node_list" (a list of
    ktest_api._inventory.Node). The clients and the nodes get `limits` (default: no limits). `ssh` is the
    class of the fake SSH client."""
    limits = limits or Limits()
    k8s = Kubernetes.__new__(Kubernetes)
    k8s._api = FakeKube(fake, limits)  # ty: ignore[invalid-assignment]
    k8s.host = FakeKube.host
    nodes = Nodes.__new__(Nodes)
    nodes._ssh = ssh(fake)  # ty: ignore[invalid-assignment]
    nodes._ansible = FakeRunner(fake)  # ty: ignore[invalid-assignment]
    nodes._inventory_data = nodes._group_vars = None
    nodes._lock, nodes._sockets = threading.Lock(), ""
    nodes.limits = limits
    nodes._nodes = [Node(spec, nodes, nodes._ssh) for spec in fake.handle("node_list", [])]
    p = Platform.__new__(Platform)
    p.k8s, p.nodes, p.wait = k8s, nodes, Wait(k8s)
    p.ansible = Ansible("/nonexistent/hosts.yaml", limits=limits)
    return p


class SDKTestCase(unittest.TestCase):
    """self.answer(method, value or fn(**params)) sets what a client call returns. self.calls records
    each call. self.t is a Platform with the fake clients. The test makes it at its first use, so that
    the answer of "node_list" can come after setUp."""

    @override
    def setUp(self) -> None:
        self.fake = Fake()
        self.calls = self.fake.calls
        self._t: Platform | None = None

    @property
    def t(self) -> Platform:
        if self._t is None:
            self._t = fake_platform(self.fake)
        return self._t

    def node_named(self, name: str) -> Node:
        """The node with this name. Fails the test if there is none."""
        node = self.t.node(name)
        assert node is not None, f"no node {name}"
        return node

    def answer(self, method: str, value: Any) -> None:
        self.fake.answers[method] = value if callable(value) else (lambda **_: value)

    def methods(self) -> list[str]:
        return [m for m, _ in self.calls]
