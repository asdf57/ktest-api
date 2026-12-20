"""An MCP server that gives an agent tools on a site. It needs the extra ktest-api[mcp]:

    python -m ktest_api.mcp_server --inventory hosts.yaml [--allow-write k8s_rollout_restart]

The server is read-only by default: it offers each tool of ReadTools. It offers a tool of WriteTools
only if --allow-write names it. The server is the limit. Give the agent only these tools: no shell,
no file tools, no web.
- Each tool runs fixed commands. A value of the agent goes to a node only as one argument of an exact
  command (a list), never through a shell.
- The tools take names and literal text, not regular expressions. ktest-api checks the form of each
  value (a unit, a time, a package name) before it sends it.
- node_file reads only under FILE_DIRS, and refuses SECRET_FILES. k8s_get and k8s_list refuse Secrets.
- Each tool limits the size of its answer.
Each call goes to stderr.
"""

import argparse
import logging
import dataclasses
import fnmatch
import os
import posixpath
import re
import sys
import time
import collections
from collections.abc import Callable
from typing import Any, ParamSpec, TypeVar

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from .node import Node
from .kubernetes import Event
from ._values import RestartKind, Table
from .concourse import Concourse
from .errors import Error
from .platform import Platform

P = ParamSpec("P")
R = TypeVar("R")

# node_file reads only under these directories, and never a file that matches SECRET_FILES (also
# after the symlinks). fnmatch: "*" also matches "/".
FILE_DIRS = ("/etc/", "/proc/", "/sys/", "/var/log/")
SECRET_FILES = [
    "/etc/shadow*",
    "/etc/gshadow*",
    "/etc/sudoers*",
    "/etc/ssh/*key*",
    "/etc/kubernetes/*.conf",
    "/proc/kcore",
    "/proc/*/environ",
    "/proc/*/mem",
    "/proc/*/root*",
    "/proc/*/cwd*",
    "/proc/*/fd/*",
    "/proc/*/map_files/*",
    "*.key",
    "*.p12",
    "*.pfx",
    "*.jks",
    "*secret*",
    "*token*",
    "*password*",
    "*credential*",
]
FILE_LIMIT = 65536  # characters of a file in one answer

# Kubernetes kinds that k8s_get and k8s_list refuse.
SECRET_KINDS = {"secret"}

TEXT_LIMIT = 200  # characters of a literal search text

# The largest limits that an agent can ask for.
MAX_ENTRIES = 1000
MAX_LINES = 2000
MAX_LOG_BYTES = 200_000_000  # ci_build_log stops reading a build log after this many bytes
MAX_ITEMS = 500


# The certificates of a kubeadm cluster.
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
    except Error as e:
        raise ToolError(str(e)) from e


def as_dicts(items: list[Any]) -> list[dict[str, Any]]:
    """Dataclass objects as dicts."""
    return [dataclasses.asdict(i) for i in items]


def at_most(limit: int, value: int, what: str) -> int:
    """The value, if it is from 1 to limit. Raises ToolError if not."""
    if not 1 <= value <= limit:
        raise ToolError(f"{what} must be from 1 to {limit}")
    return value


def file_refusal(path: str) -> str | None:
    """Why node_file does not read the path, or None if it reads it."""
    if not path.startswith("/") or posixpath.normpath(path) != path:
        return "give an absolute path without '.', '..' or '//'"
    if not path.startswith(FILE_DIRS):
        return f"node_file reads only under {', '.join(FILE_DIRS)}"
    if any(fnmatch.fnmatchcase(path.lower(), p) for p in SECRET_FILES):
        return "the file can hold a secret"
    return None


def not_secret(kind: str) -> str:
    """The kind, if k8s_get and k8s_list may read it. Raises ToolError for a Secret."""
    if kind.lower() in SECRET_KINDS:
        raise ToolError(f"the tools do not read the kind {kind}")
    return kind


class ReadTools:
    """The tools that only read. Each public method is a tool, and the server always offers it."""

    def __init__(self, api: Platform, ci: Concourse | None = None) -> None:
        self.api = api
        self.ci = ci  # None: the server has no CI tool

    def _node(self, name: str) -> Node:
        """The node with this name. A wrong name goes to the agent as a ToolError."""
        node = ask(self.api.node, name)
        if node is None:
            raise ToolError(f"no node {name!r}; nodes: {[n.name for n in self.api.nodes]}")
        return node

    def nodes(self) -> list[dict[str, Any]]:
        """The nodes of the site: the name to give the other tools, the address, the inventory groups,
        and if the node is in the cluster."""
        return [
            {"name": n.name, "address": n.address, "groups": n.inventory.groups, "in_cluster": n.in_cluster}
            for n in self.api.nodes
        ]

    def node_journal(
        self,
        node: str,
        units: list[str] | None = None,
        text: str | None = None,
        boot: int | None = 0,
        since: str | None = None,
        until: str | None = None,
        priority: str | None = None,
        kernel: bool = False,
        max_entries: int = 200,
    ) -> dict[str, Any]:
        """The journal entries of a node. boot: 0 is the current boot, -1 the previous, null all boots.
        since/until: a journalctl time ("-10m", "2026-12-15 10:00:00"). text: only the entries whose
        message contains this text (literal, case-sensitive, at most 200 characters). priority: for
        example "err" or "0..3". kernel=true gives the kernel messages (as dmesg). t is the seconds
        since the boot."""
        if text is not None and not 1 <= len(text) <= TEXT_LIMIT:
            raise ToolError(f"text must have 1 to {TEXT_LIMIT} characters")
        j = ask(
            self._node(node).journal.entries,
            units=units,
            grep=re.escape(text) if text else None,
            boot=boot,
            since=since,
            until=until,
            priority=priority,
            kernel=kernel,
            max_entries=at_most(MAX_ENTRIES, max_entries, "max_entries"),
        )
        return {"matched": j.matched, "entries": as_dicts(j.entries)}

    def node_file(self, node: str, path: str) -> dict[str, Any]:
        """The content of a file on a node under /etc, /proc, /sys or /var/log. A sysctl is also a file.
        The tool refuses files that can hold a secret (keys, kubeconfigs, /etc/shadow, ...). The
        answer has at most 65536 characters: truncated tells if the file is longer."""
        n = self._node(node)
        why = file_refusal(path)
        if why:
            raise ToolError(f"{path}: {why}")
        real = ask(n.real_path, path)
        if real is None:
            return {"exists": False}
        why = file_refusal(real)
        if why:
            raise ToolError(f"{path} is {real}: {why}")
        content = ask(n.file, real)
        if content is None:
            return {"exists": False}
        return {"exists": True, "path": real, "truncated": len(content) > FILE_LIMIT, "content": content[:FILE_LIMIT]}

    def node_processes(self, node: str, name: str = "") -> list[dict[str, Any]]:
        """The processes on a node whose command name contains name (literal; empty: all). Each has
        its state as the STAT column of ps (R, S, D, Z, ...), its age in seconds and its command line."""
        if len(name) > TEXT_LIMIT:
            raise ToolError(f"name must have at most {TEXT_LIMIT} characters")
        return as_dicts(ask(self._node(node).processes, re.escape(name)))

    def node_packages(self, node: str, pattern: str = "*") -> list[dict[str, Any]]:
        """The dpkg packages on a node whose names match pattern: a package name with the glob
        characters *, ? and [...], for example "kube*"."""
        return as_dicts(ask(self._node(node).dpkg.packages, pattern))

    def node_kernel_problems(self, node: str, boot: int | None = 0, max_entries: int = 200) -> dict[str, Any]:
        """A short form for common kernel problems: hung tasks, OOM kills, Oops and BUG, lockups,
        segfaults, disk I/O errors, a full conntrack table. boot: 0 is the current boot, -1 the previous,
        null all boots. For other messages, or the messages around one, use node_journal with kernel=true
        and since/until."""
        j = ask(
            self._node(node).journal.kernel_problems,
            boot=boot,
            max_entries=at_most(MAX_ENTRIES, max_entries, "max_entries"),
        )
        return {"matched": j.matched, "entries": as_dicts(j.entries)}

    def node_journal_boots(self, node: str) -> list[dict[str, Any]]:
        """The boots in the journal of a node, oldest first. index is the boot for node_journal. The
        times of the first and last entry are Unix seconds; the last entry before a crash is the last
        sign of life."""
        return as_dicts(ask(self._node(node).journal.boots))

    def node_resources(self, node: str) -> dict[str, Any]:
        """The memory (in MiB), the load average and the pressure (PSI) of a node. The pressure is the
        text of /proc/pressure/<x>, or null if the kernel has no PSI."""
        n = self._node(node)
        meminfo = ask(n.file, "/proc/meminfo") or ""
        mem = {k: int(v.split()[0]) // 1024 for k, v in (line.split(":", 1) for line in meminfo.splitlines())}
        load = (ask(n.file, "/proc/loadavg") or "").split()
        keys = ("MemTotal", "MemAvailable", "Cached", "SwapTotal", "SwapFree")
        return {
            "memory_mib": {k: mem.get(k) for k in keys},
            "load": {"1m": load[0], "5m": load[1], "15m": load[2], "running/total": load[3]},
            "cpus_online": (ask(n.file, "/sys/devices/system/cpu/online") or "").strip(),
            "pressure": {x: ask(n.file, f"/proc/pressure/{x}") for x in PRESSURE},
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
            cert = ask(n.certificate, path)
            if cert is not None:
                found.append(dict(dataclasses.asdict(cert), days_left=int((cert.not_after - now) / 86400)))
        return found

    def node_iptables(
        self, node: str, table: Table = "filter", chain: str | None = None, max_rules: int = 200
    ) -> dict[str, Any]:
        """The IPv4 iptables rules of a node. table: filter, nat, mangle, raw or security. Without chain: each chain
        and its number of rules. With chain: the first max_rules rules of that chain."""
        at_most(MAX_ITEMS, max_rules, "max_rules")
        chains = ask(self._node(node).netns.iptables, table)
        if chain is None:
            return {
                "table": table,
                "rules": sum(map(len, chains.values())),
                "chains": {c: len(r) for c, r in chains.items()},
            }
        if chain not in chains:
            raise ToolError(f"{node}: table {table} has no chain {chain}")
        rules = chains[chain]
        return {"table": table, "chain": chain, "rules_total": len(rules), "rules": rules[:max_rules]}

    def node_containers(self, node: str, state: str | None = None) -> list[dict[str, Any]]:
        """The containers of the container runtime on a node, also the exited ones, oldest first.
        state: created, running, exited or unknown. It works also when the API server is down."""
        return as_dicts(ask(self._node(node).cri.containers, state=state))

    def node_interfaces(self, node: str) -> list[dict[str, Any]]:
        """The network interfaces of a node: the name, the kind, the MTU, up or down, the addresses."""
        return as_dicts(ask(self._node(node).netns.interfaces))

    def node_units(self, node: str) -> list[dict[str, Any]]:
        """The systemd units that started in the current boot of a node, in the order of their start,
        with their state, result and restarts. The times are seconds since the boot."""
        return as_dicts(ask(self._node(node).systemd.unit_timeline))

    def k8s_get(self, api_version: str, kind: str, name: str, namespace: str | None = None) -> dict[str, Any] | None:
        """One Kubernetes object, or null if it does not exist. The tool does not read Secrets."""
        return ask(self.api.k8s.get, api_version, not_secret(kind), name, namespace)

    def k8s_list(
        self,
        api_version: str,
        kind: str,
        namespace: str | None = None,
        all_namespaces: bool = False,
        label_selector: str | None = None,
        field_selector: str | None = None,
        max_items: int = 100,
    ) -> dict[str, Any]:
        """The Kubernetes objects of a kind, in one namespace or in all namespaces: the first max_items,
        and the total. The tool does not read Secrets."""
        limit = at_most(MAX_ITEMS, max_items, "max_items")
        found = ask(
            self.api.k8s.list,
            api_version,
            not_secret(kind),
            namespace=namespace,
            all_namespaces=all_namespaces,
            label_selector=label_selector,
            field_selector=field_selector,
        )
        return {"total": len(found), "items": list(found)[:limit]}

    def k8s_logs(
        self, namespace: str, pod: str, container: str | None = None, tail: int = 200, previous: bool = False
    ) -> str | None:
        """The log of a container of a pod (null if the pod does not exist). previous=true gives the log of
        the container before its last restart."""
        tail = at_most(MAX_LINES, tail, "tail")
        return ask(self.api.k8s.logs, namespace, pod, container=container, tail=tail, previous=previous)

    def k8s_events(
        self, namespace: str | None = None, object_name: str | None = None, warnings_only: bool = False
    ) -> list[dict[str, Any]]:
        """The Kubernetes events, oldest first: the reason why a pod does not start, is killed or
        restarts. namespace: null for all namespaces. object_name: only the events of that object."""
        events = ask(self.api.k8s.events, namespace=namespace, object_name=object_name, warnings_only=warnings_only)
        return [event_row(e) for e in events]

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
        self,
        pipeline: str,
        job: str,
        build_number: int,
        attempt: int = 0,
        lines: int = 200,
        start: int | None = None,
        match: str | None = None,
    ) -> dict[str, Any]:
        """The log of a Concourse build of a job (build_number as in the UI), without color codes. attempt 0
        is the build itself; attempt N is its Nth rerun (build.N in the Concourse UI).
        - start=None: the last `lines` lines. start=K: `lines` lines from line K (1 is the first line);
          the tool stops reading there, so this is quick for a large log.
        - match: only the lines that contain this text (plain text, not a pattern). Each line then starts
          with its line number.
        The tool reads at most 200 MB of a log; "truncated" is then true. "read" is the number of lines read."""
        if self.ci is None:
            raise ToolError("the server has no Concourse")
        lines = at_most(MAX_LINES, lines, "lines")
        if start is not None and start < 1:
            raise ToolError("start must be 1 or more")
        found = ask(self.ci.build_log_lines, pipeline, job, build=build_number, attempt=attempt)
        if found is None:
            return {"found": False}
        kept: collections.deque[str] = collections.deque(maxlen=lines if start is None else None)
        size, number, truncated = 0, 0, False
        try:
            for number, line in enumerate(found, 1):
                size += len(line) + 1
                if size > MAX_LOG_BYTES:
                    truncated = True
                    break
                if start is not None and number < start:
                    continue
                line = ANSI.sub("", line).replace("\r", "")
                if match is not None:
                    if match not in line:
                        continue
                    line = f"{number}: {line}"
                kept.append(line)
                if start is not None and len(kept) == lines:
                    break
        except Error as e:
            raise ToolError(str(e)) from e
        finally:
            found.close()  # stop the download
        return {"found": True, "read": number, "truncated": truncated, "log": "\n".join(kept)}


ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")  # a color or cursor code in a terminal log


def event_row(e: Event) -> dict[str, Any]:
    """The fields of an event that tell what happened."""
    return {
        "time": e.time,
        "type": e.type,
        "reason": e.reason,
        "object": f"{e.kind}/{e.namespace}/{e.name}",
        "message": e.message,
        "count": e.count,
    }


def node_row(n: dict[str, Any]) -> dict[str, Any]:
    """The fields of a Node object that tell its health."""
    status, spec = n.get("status") or {}, n.get("spec") or {}
    info = status.get("nodeInfo") or {}
    return {
        "name": (n.get("metadata") or {}).get("name") or "",
        "conditions": [
            {k: c.get(k) or "" for k in ("type", "status", "reason", "lastTransitionTime")}
            for c in status.get("conditions") or []
        ],
        "unschedulable": spec.get("unschedulable") is True,
        "taints": [{k: t.get(k) or "" for k in ("key", "value", "effect")} for t in spec.get("taints") or []],
        "allocatable": dict(status.get("allocatable") or {}),
        "kubelet": info.get("kubeletVersion") or "",
        "kernel": info.get("kernelVersion") or "",
        "os": info.get("osImage") or "",
        "runtime": info.get("containerRuntimeVersion") or "",
    }


INSTRUCTIONS = """Read-only tools for the nodes and the Kubernetes cluster of a site. Start with nodes.
- Services, their state and their start order: node_units (the times are seconds since the boot).
- Processes, their state and command line: node_processes.
- Logs: node_journal for systemd units, kernel=true for the kernel (dmesg), boot=-1 for the boot before;
  k8s_logs for a pod, previous=true for the container before a restart.
- First checks: k8s_nodes and k8s_events for the cluster; node_kernel_problems, node_journal_boots, node_resources,
  node_filesystems and node_certificates for a node. Times are Unix seconds unless a tool tells else.
- Network: node_interfaces, node_iptables. Containers without the API: node_containers.
- Objects: k8s_pods, k8s_get, k8s_list (no Secrets). Files and sysctls: node_file (under /etc, /proc, /sys, /var/log).
- CI: ci_build_log gives the log of a Concourse build, if the server has a Concourse.
- A tool that changes the site exists only if the operator allowed it, for example k8s_rollout_restart.
  Use it only when the user asks for that change."""


class WriteTools:
    """The tools that change the site. Each public method is a tool. The server offers it only if
    --allow-write names it. A write tool does one narrow change."""

    def __init__(self, api: Platform) -> None:
        self.api = api

    def k8s_rollout_restart(self, kind: RestartKind, name: str, namespace: str) -> dict[str, str]:
        """Restart the pods of a Deployment, StatefulSet or DaemonSet, as `kubectl rollout restart`
        does: the controller replaces each pod in turn. A restart has no undo."""
        ask(self.api.k8s.rollout_restart, kind, name, namespace)
        return {"restarted": f"{kind}/{namespace}/{name}"}


def tool_names(cls: type) -> list[str]:
    """The names of the tools of a tool class: its public methods."""
    return [name for name in vars(cls) if not name.startswith("_")]


READ_HINT = ToolAnnotations(read_only_hint=True)
WRITE_HINT = ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=False)


def check_write_tools(names: list[str]) -> None:
    """Raises ValueError if a name is not a tool of WriteTools."""
    unknown = sorted(set(names) - set(tool_names(WriteTools)))
    if unknown:
        raise ValueError(f"no write tool {', '.join(unknown)}; the write tools: {', '.join(tool_names(WriteTools))}")


def build(read: ReadTools, write: WriteTools, allow_write: list[str] | None = None) -> MCPServer:
    """The server with each tool of ReadTools, and the tools of WriteTools in allow_write. Without a
    Concourse: no ci_build_log.

    Raises ValueError if allow_write has a name that is not a write tool."""
    allowed = allow_write or []
    check_write_tools(allowed)
    server = MCPServer("ktest-api", instructions=INSTRUCTIONS)
    for name in tool_names(ReadTools):
        if name != "ci_build_log" or read.ci is not None:
            server.add_tool(getattr(read, name), annotations=READ_HINT)
    for name in allowed:
        server.add_tool(getattr(write, name), annotations=WRITE_HINT)
    return server


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="python -m ktest_api.mcp_server", description=__doc__.split("\n\n", maxsplit=1)[0]
    )
    parser.add_argument("--inventory", required=True, help="the Ansible inventory of the nodes")
    parser.add_argument("--user", help="the SSH user (default: from the inventory)")
    parser.add_argument("--ssh-key", help="the private SSH key of that user")
    parser.add_argument("--kubeconfig", help="default: $KUBECONFIG, then ~/.kube/config")
    parser.add_argument("--context", help="the context of the kubeconfig")
    parser.add_argument("--concourse-url", help="a Concourse for the tool ci_build_log (password: $CONCOURSE_PASSWORD)")
    parser.add_argument("--concourse-user", default="ktest", help="a local Concourse user that can only read")
    parser.add_argument("--concourse-team", default="main")
    parser.add_argument(
        "--allow-write",
        action="append",
        default=[],
        metavar="TOOL",
        help="offer this write tool; give it once for each tool (default: none). The write tools: "
        + ", ".join(tool_names(WriteTools)),
    )
    a = parser.parse_args()
    try:
        check_write_tools(a.allow_write)
    except ValueError as e:
        parser.error(str(e))
    ci = None
    if a.concourse_url:
        password = os.environ.get("CONCOURSE_PASSWORD")
        if password is None:
            parser.error("--concourse-url needs the environment variable CONCOURSE_PASSWORD")
        ci = Concourse(a.concourse_url, a.concourse_user, password, team=a.concourse_team)
    # stdout carries the MCP messages, so the log goes to stderr.
    logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    with Platform(
        inventory=a.inventory,
        ssh_key=a.ssh_key,
        kubeconfig=a.kubeconfig,
        context=a.context,
        user=a.user,
        share_connections=True,
    ) as api:
        build(ReadTools(api, ci), WriteTools(api), a.allow_write).run("stdio")


if __name__ == "__main__":
    main()
