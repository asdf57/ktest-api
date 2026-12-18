"""An MCP server that gives an agent read-only tools on a site. It needs the extra
ktest-api[mcp]:

    python -m ktest_api.mcp_server --inventory hosts.yaml --user ktest-ro --context readonly

The server offers a tool only if the scope of its ktest-api method (ktest_api.scope) is in the role
readonly. The tools run without sudo. The real limit is the SSH user and the Kubernetes RBAC of the
context: hack/readonly-access.sh makes them. Before the server starts, it does a sanity check of that
access, and refuses to start if sudo works on a node or if the context can change objects. Each call
goes to stderr.
"""

import argparse
import dataclasses
import json
import os
import re
import sys
import time
import types
from collections.abc import Callable
from typing import Any, ParamSpec, TypeVar

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from ._api import K8s, Node
from .concourse import Concourse
from ._json import Json
from .cri import Cri
from ._current import KtestError, engine
from .net import Endpoint
from .scope import ROLES, Scope, scope_of
from .session import Config, Session, connect

P = ParamSpec("P")
R = TypeVar("R")

# The Kubernetes access that a read-only context must not have: verb, resource, subresource.
# The same list as hack/readonly-access.sh check-k8s.
FORBIDDEN = [
    ("get", "secrets", ""),
    ("create", "pods", ""),
    ("delete", "pods", ""),
    ("patch", "nodes", ""),
    ("create", "pods", "exec"),
    ("get", "nodes", "proxy"),
    ("impersonate", "users", ""),
    ("impersonate", "serviceaccounts", ""),
]


# The certificates of a kubeadm cluster. The files in ROOT_ONLY need root: hack/readonly-access.sh
# gives sudo rules for the same files.
ROOT_ONLY = "/var/lib/kubelet/pki/"
CERTIFICATES = [
    "/etc/kubernetes/pki/ca.crt",
    "/etc/kubernetes/pki/apiserver.crt",
    "/etc/kubernetes/pki/apiserver-etcd-client.crt",
    "/etc/kubernetes/pki/apiserver-kubelet-client.crt",
    "/etc/kubernetes/pki/front-proxy-ca.crt",
    "/etc/kubernetes/pki/front-proxy-client.crt",
    "/etc/kubernetes/pki/etcd/ca.crt",
    "/etc/kubernetes/pki/etcd/server.crt",
    "/etc/kubernetes/pki/etcd/peer.crt",
    "/etc/kubernetes/pki/etcd/healthcheck-client.crt",
    "/var/lib/kubelet/pki/kubelet-client-current.pem",
    "/var/lib/kubelet/pki/kubelet.crt",
]

# Filesystems that node_filesystems leaves out unless pseudo=true: they use no disk.
PSEUDO_FILESYSTEMS = {"tmpfs", "devtmpfs", "overlay", "squashfs", "nsfs", "efivarfs"}

PRESSURE = ("cpu", "memory", "io")


def ask(fn: Callable[P, R], *args: P.args, **kwargs: P.kwargs) -> R:
    """Call a ktest-api method for a tool, and log the call to stderr. A ktest-api error becomes a
    ToolError: the agent gets its message."""
    owner = getattr(fn, "__self__", None)
    where = f" on {owner.name}" if isinstance(owner, Node) else ""
    print(f"call {getattr(fn, '__qualname__', fn)}{where} {args} {kwargs}", file=sys.stderr, flush=True)
    try:
        return fn(*args, **kwargs)
    except (KtestError, KeyError, ValueError, re.error) as e:
        raise ToolError(str(e)) from e


def as_dicts(items: list[Any]) -> list[dict[str, Any]]:
    """Dataclass objects as dicts."""
    return [dataclasses.asdict(i) for i in items]


class Tools:
    """The tools of the server. Each tool calls one ktest-api method (see TOOLS)."""

    def __init__(self, api: Session, ci: Concourse | None = None) -> None:
        self.api = api
        self.ci = ci  # None: the server has no CI tool

    def _node(self, name: str) -> Node:
        """The node with this name. A wrong name goes to the agent as a ToolError."""
        return ask(self.api.node, name)

    def nodes(self) -> list[dict[str, Any]]:
        """The nodes of the site: the name to give the other tools, the address, the inventory groups,
        and if the node is in the cluster."""
        return [
            {"name": n.name, "address": n.address, "groups": n.groups, "in_cluster": n.in_cluster}
            for n in self.api.nodes
        ]

    def node_journal(
        self,
        node: str,
        units: list[str] | None = None,
        grep: str | None = None,
        boot: int | None = 0,
        since: str | None = None,
        until: str | None = None,
        priority: str | None = None,
        kernel: bool = False,
        max_entries: int = 200,
    ) -> dict[str, Any]:
        """The journal entries of a node. boot: 0 is the current boot, -1 the previous, null all boots.
        since/until: a journalctl time ("-10m", "2026-12-15 10:00:00"). grep: a regular expression.
        priority: for example "err" or "0..3". kernel=true gives the kernel messages (as dmesg), for
        example grep "blocked for more than|hung_task|Oops|BUG:". t is the seconds since the boot."""
        j = ask(
            self._node(node).journal,
            units=units,
            grep=grep,
            boot=boot,
            since=since,
            until=until,
            priority=priority,
            kernel=kernel,
            max_entries=max_entries,
            sudo=False,
        )
        return {"matched": j.matched, "entries": as_dicts(j.entries)}

    def node_file(self, node: str, path: str) -> str | None:
        """The content of a file on a node, or null if it does not exist. A sysctl is also a file."""
        return ask(self._node(node).file, path, sudo=False)

    def node_processes(self, node: str, comm: str = ".") -> list[dict[str, Any]]:
        """The processes on a node whose command name matches the regular expression comm (default:
        all). Each has its state as the STAT column of ps (R, S, D, Z, ...), its age in seconds and its
        command line."""
        return as_dicts(ask(self._node(node).processes, comm))

    def node_packages(self, node: str, pattern: str = "*") -> list[dict[str, Any]]:
        """The dpkg packages on a node whose names match the glob pattern, for example "kube*"."""
        return as_dicts(ask(self._node(node).packages, pattern))

    def node_kernel_problems(self, node: str, boot: int | None = 0, max_entries: int = 200) -> dict[str, Any]:
        """A short form for common kernel problems: hung tasks, OOM kills, Oops and BUG, lockups,
        segfaults, disk I/O errors, a full conntrack table. boot: 0 is the current boot, -1 the previous,
        null all boots. For other messages, or the messages around one, use node_journal with kernel=true
        and since/until."""
        j = ask(self._node(node).kernel_problems, boot=boot, max_entries=max_entries, sudo=False)
        return {"matched": j.matched, "entries": as_dicts(j.entries)}

    def node_journal_boots(self, node: str) -> list[dict[str, Any]]:
        """The boots in the journal of a node, oldest first. index is the boot for node_journal. The
        times of the first and last entry are Unix seconds; the last entry before a crash is the last
        sign of life."""
        return as_dicts(ask(self._node(node).journal_boots, sudo=False))

    def node_resources(self, node: str) -> dict[str, Any]:
        """The memory (in MiB), the load average and the pressure (PSI) of a node. The pressure is the
        text of /proc/pressure/<x>, or null if the kernel has no PSI."""
        n = self._node(node)
        meminfo = ask(n.file, "/proc/meminfo", sudo=False) or ""
        mem = {k: int(v.split()[0]) // 1024 for k, v in (line.split(":", 1) for line in meminfo.splitlines())}
        load = (ask(n.file, "/proc/loadavg", sudo=False) or "").split()
        keys = ("MemTotal", "MemAvailable", "Cached", "SwapTotal", "SwapFree")
        return {
            "memory_mib": {k: mem.get(k) for k in keys},
            "load": {"1m": load[0], "5m": load[1], "15m": load[2], "running/total": load[3]},
            "cpus_online": (ask(n.file, "/sys/devices/system/cpu/online", sudo=False) or "").strip(),
            "pressure": {x: ask(n.file, f"/proc/pressure/{x}", sudo=False) for x in PRESSURE},
        }

    def node_filesystems(self, node: str, pseudo: bool = False) -> list[dict[str, Any]]:
        """The mounted filesystems of a node with their size, use and inodes, in bytes. all=false leaves
        out tmpfs, overlay and the other filesystems that use no disk; pseudo=true keeps them."""
        found = ask(self._node(node).filesystems)
        return [
            dict(dataclasses.asdict(f), used_percent=round(100 * f.used / f.size) if f.size else 0)
            for f in found
            if pseudo or f.kind not in PSEUDO_FILESYSTEMS
        ]

    def node_certificates(self, node: str) -> list[dict[str, Any]]:
        """The Kubernetes certificates of a node (the kubeadm paths) with their end date and the days
        that are left. A path that does not exist on the node is not in the list."""
        n = self._node(node)
        now = time.time()
        found = []
        for path in CERTIFICATES:
            cert = ask(n.certificate, path, sudo=path.startswith(ROOT_ONLY))
            if cert is not None:
                found.append(dict(dataclasses.asdict(cert), days_left=int((cert.not_after - now) / 86400)))
        return found

    def node_iptables(self, node: str, table: str = "filter", chain: str | None = None) -> dict[str, Any]:
        """The IPv4 iptables rules of a node. table: filter, nat, mangle or raw. Without chain: each chain
        and its number of rules. With chain: the rules of that chain."""
        chains = ask(self._node(node).iptables, table)
        if chain is None:
            return {
                "table": table,
                "rules": sum(map(len, chains.values())),
                "chains": {c: len(r) for c, r in chains.items()},
            }
        if chain not in chains:
            raise ToolError(f"{node}: table {table} has no chain {chain}")
        return {"table": table, "chain": chain, "rules": chains[chain]}

    def node_containers(self, node: str, state: str | None = None) -> list[dict[str, Any]]:
        """The containers of the container runtime on a node, also the exited ones, oldest first.
        state: created, running, exited or unknown. It works also when the API server is down."""
        return as_dicts(ask(self._node(node).cri.containers, state=state))

    def node_interfaces(self, node: str) -> list[dict[str, Any]]:
        """The network interfaces of a node: the name, the kind, the MTU, up or down, the addresses."""
        return as_dicts(ask(self._node(node).interfaces, sudo=False))

    def node_units(self, node: str) -> list[dict[str, Any]]:
        """The systemd units that started in the current boot of a node, in the order of their start,
        with their state, result and restarts. The times are seconds since the boot."""
        return as_dicts(ask(self._node(node).unit_timeline))

    def k8s_get(self, api_version: str, kind: str, name: str, namespace: str | None = None) -> dict[str, Any] | None:
        """One Kubernetes object, or null if it does not exist."""
        return ask(self.api.k8s.get, api_version, kind, name, namespace)

    def k8s_list(
        self,
        api_version: str,
        kind: str,
        namespace: str | None = None,
        all_namespaces: bool = False,
        label_selector: str | None = None,
        field_selector: str | None = None,
    ) -> list[dict[str, Any]]:
        """The Kubernetes objects of a kind, in one namespace or in all namespaces."""
        return list(
            ask(
                self.api.k8s.list,
                api_version,
                kind,
                namespace=namespace,
                all_namespaces=all_namespaces,
                label_selector=label_selector,
                field_selector=field_selector,
            )
        )

    def k8s_logs(
        self, namespace: str, pod: str, container: str | None = None, tail: int = 200, previous: bool = False
    ) -> str | None:
        """The log of a container of a pod (null if the pod does not exist). previous=true gives the log of
        the container before its last restart."""
        return ask(self.api.k8s.logs, namespace, pod, container=container, tail=tail, previous=previous)

    def k8s_events(
        self, namespace: str | None = None, object_name: str | None = None, warnings_only: bool = False
    ) -> list[dict[str, Any]]:
        """The Kubernetes events, oldest first: the reason why a pod does not start, is killed or
        restarts. namespace: null for all namespaces. object_name: only the events of that object."""
        selector = ",".join(
            f for f in (object_name and f"involvedObject.name={object_name}", warnings_only and "type=Warning") if f
        )
        events = ask(
            self.api.k8s.list,
            "v1",
            "Event",
            namespace=namespace,
            all_namespaces=namespace is None,
            field_selector=selector or None,
        )
        rows = [event_row(e) for e in events]
        return sorted(rows, key=lambda r: r["time"])

    def k8s_nodes(self) -> list[dict[str, Any]]:
        """The nodes as the API sees them: the conditions (Ready, MemoryPressure, DiskPressure, ...),
        the taints, if they are cordoned, the allocatable resources and the versions."""
        return [node_row(n) for n in ask(self.api.k8s.list, "v1", "Node")]

    def k8s_pods(
        self, namespace: str | None = None, selector: str | None = None, node: str | None = None
    ) -> list[dict[str, Any]]:
        """The pods, with the state as the STATUS column of kubectl, ready, restarts and the node."""
        pods = ask(self.api.k8s.pods, namespace=namespace, selector=selector, node=node)
        return [{k: v for k, v in dataclasses.asdict(p).items() if k != "raw"} for p in pods]

    def ci_build_log(
        self, pipeline: str, job: str, build_number: int, attempt: int = 0, tail_lines: int = 200
    ) -> dict[str, Any]:
        """The log of a Concourse build of a job (build_number as in the UI): the last tail_lines lines,
        without color codes. attempt 0 is the build itself; attempt N is its Nth rerun (build.N in the Concourse UI)."""
        if self.ci is None:
            raise ToolError("the server has no Concourse")
        log = ask(self.ci.build_log, pipeline, job, build=build_number, attempt=attempt)
        if log is None:
            return {"found": False}
        lines = ANSI.sub("", log).replace("\r", "").splitlines()
        return {"found": True, "lines": len(lines), "log": "\n".join(lines[-tail_lines:])}


ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")  # a color or cursor code in a terminal log


def event_row(e: Json) -> dict[str, Any]:
    """The fields of an event that tell what happened."""
    obj = e.obj("involvedObject")
    return {
        "time": e.str("lastTimestamp", default=None) or e.str("eventTime", default=None) or "",
        "type": e.str("type", default=""),
        "reason": e.str("reason", default=""),
        "object": f"{obj.str('kind', default='')}/{obj.str('namespace', default='')}/{obj.str('name', default='')}",
        "message": e.str("message", default=""),
        "count": e.int("count", default=1),
    }


def node_row(n: Json) -> dict[str, Any]:
    """The fields of a Node object that tell its health."""
    info = n.obj("status", "nodeInfo")
    return {
        "name": n.str("metadata", "name"),
        "conditions": [
            {k: c.str(k, default="") for k in ("type", "status", "reason", "lastTransitionTime")}
            for c in n.objs("status", "conditions")
        ],
        "unschedulable": n.bool("spec", "unschedulable", default=False),
        "taints": [{k: t.str(k, default="") for k in ("key", "value", "effect")} for t in n.objs("spec", "taints")],
        "allocatable": dict(n.obj("status", "allocatable")),
        "kubelet": info.str("kubeletVersion", default=""),
        "kernel": info.str("kernelVersion", default=""),
        "os": info.str("osImage", default=""),
        "runtime": info.str("containerRuntimeVersion", default=""),
    }


INSTRUCTIONS = """Read-only tools for the nodes and the Kubernetes cluster of a site. Start with nodes.
- Services, their state and their start order: node_units (the times are seconds since the boot).
- Processes, their state and command line: node_processes.
- Logs: node_journal for systemd units, kernel=true for the kernel (dmesg), boot=-1 for the boot before;
  k8s_logs for a pod, previous=true for the container before a restart.
- First checks: k8s_nodes and k8s_events for the cluster; node_kernel_problems, node_journal_boots, node_resources,
  node_filesystems and node_certificates for a node. Times are Unix seconds unless a tool tells else.
- Network: node_interfaces, node_iptables. Containers without the API: node_containers.
- Objects: k8s_pods, k8s_get, k8s_list. Files and sysctls: node_file.
- CI: ci_build_log gives the log of a Concourse build, if the server has a Concourse."""

# Each tool and the ktest-api method that it calls. The scope of the method selects the tool.
# The tool "nodes" reads only the inventory, so it has no scope.
TOOLS: list[tuple[Callable[..., object], Callable[..., object]]] = [
    (Tools.node_journal, Node.journal),
    (Tools.node_file, Node.file),
    (Tools.node_processes, Node.processes),
    (Tools.node_packages, Node.packages),
    (Tools.node_kernel_problems, Node.kernel_problems),
    (Tools.node_journal_boots, Node.journal_boots),
    (Tools.node_resources, Node.file),
    (Tools.node_filesystems, Node.filesystems),
    (Tools.node_certificates, Node.certificate),
    (Tools.node_iptables, Node.iptables),
    (Tools.node_containers, Cri.containers),
    (Tools.node_interfaces, Endpoint.interfaces),
    (Tools.node_units, Node.unit_timeline),
    (Tools.k8s_get, K8s.get),
    (Tools.k8s_list, K8s.list),
    (Tools.k8s_logs, K8s.logs),
    (Tools.k8s_events, K8s.list),
    (Tools.k8s_nodes, K8s.list),
    (Tools.k8s_pods, K8s.pods),
    (Tools.ci_build_log, Concourse.build_log),
]


def build(tools: Tools, scopes: frozenset[Scope]) -> MCPServer:
    """The server with the tools whose method has a scope in `scopes`."""
    server = MCPServer("ktest-api", instructions=INSTRUCTIONS)
    server.add_tool(tools.nodes, annotations=ToolAnnotations(read_only_hint=True))
    for tool, method in TOOLS:
        if tool is Tools.ci_build_log and tools.ci is None:
            continue
        if scope_of(method) in scopes:
            hint = ToolAnnotations(read_only_hint=scope_of(method) == Scope.READ)
            server.add_tool(types.MethodType(tool, tools), annotations=hint)
    return server


def k8s_allowed(verb: str, resource: str, subresource: str) -> bool:
    """True if the Kubernetes identity of the session may do the verb on the resource in all namespaces."""
    e = engine()
    attributes = {"verb": verb, "resource": resource, "subresource": subresource}
    review = {
        "apiVersion": "authorization.k8s.io/v1",
        "kind": "SelfSubjectAccessReview",
        "spec": {"resourceAttributes": attributes},
    }
    path = "/apis/authorization.k8s.io/v1/selfsubjectaccessreviews"
    out = e.kube.request(e.ctx, "POST", path, body=json.dumps(review).encode())
    return bool(out["status"]["allowed"])


def sudo_works(node: Node) -> bool | None:
    """True if `sudo -n true` works for the SSH user on the node. None if the node does not answer."""
    if not node.reachable():
        return None
    return node.run("sudo -n true", check=False).ok


def check_read_only(api: Session) -> None:
    """A sanity check of the access of the session. It is not the limit: the SSH user and the RBAC
    of the context are. A node that does not answer is not checked: the log tells it.

    Raises RuntimeError if sudo works on a node, or if the context has an access of FORBIDDEN."""
    for node, works in zip(api.nodes, api.nodes.run(sudo_works)):
        if works:
            raise RuntimeError(
                f"{node.name}: sudo works for the SSH user; a role that only reads needs a user without sudo"
            )
        if works is None:
            api.log(f"{node.name}: does not answer; sudo is not checked")
    for verb, resource, subresource in FORBIDDEN:
        if k8s_allowed(verb, resource, subresource):
            what = f"{resource}/{subresource}" if subresource else resource
            raise RuntimeError(f"the Kubernetes context can {verb} {what}; a read-only context must not")


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="python -m ktest_api.mcp_server", description=__doc__.split("\n\n", maxsplit=1)[0]
    )
    parser.add_argument("--inventory", required=True, help="the Ansible inventory of the nodes")
    parser.add_argument("--user", help="the SSH user, for example ktest-ro")
    parser.add_argument("--ssh-key", help="the private SSH key of that user")
    parser.add_argument("--kubeconfig", help="default: $KUBECONFIG, then ~/.kube/config")
    parser.add_argument("--context", help="the context of the kubeconfig, for example readonly")
    parser.add_argument("--concourse-url", help="a Concourse for the tool ci_build_log (password: $CONCOURSE_PASSWORD)")
    parser.add_argument("--concourse-user", default="ktest", help="a local Concourse user that can only read")
    parser.add_argument("--concourse-team", default="main")
    a = parser.parse_args()
    ci = None
    if a.concourse_url:
        ci = Concourse(a.concourse_url, a.concourse_user, os.environ["CONCOURSE_PASSWORD"], team=a.concourse_team)
    config: Config = {"inventory": a.inventory, "out": sys.stderr}
    if a.user:
        config["user"] = a.user
    if a.ssh_key:
        config["ssh_key"] = a.ssh_key
    if a.kubeconfig:
        config["kubeconfig"] = a.kubeconfig
    if a.context:
        config["context"] = a.context
    with connect(config) as api:
        check_read_only(api)
        build(Tools(api, ci), ROLES["readonly"]).run("stdio")


if __name__ == "__main__":
    main()
