"""The objects of the platform: nodes, pods, the cluster (k8s), Ansible plays and waits. Each
method is one engine call or a few commands over SSH. Nothing is recorded or undone by itself: a
change returns a Handle, and the caller calls handle.undo() if it wants the old state back."""

import atexit
import base64
import builtins
import concurrent.futures
import copy
import hashlib
import io
import datetime
import json
import logging
import math
import os
import re
import shlex
import shutil
import tarfile
import tempfile
import threading
import time
import urllib.parse
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from types import TracebackType
from typing import Any, Literal, TypeAlias, TypeVar, overload, get_args, override

from ._json import JSON, Json, JSONError, JSONInput, JSONValue, get_dict, get_list, loads, plain
from ._current import CommandFailed, InvalidValue, KtestError
from ._progress import PROGRESS_EVERY, progress_line
from . import _values
from ._values import RestartKind, ScaleKind, Table
from .cri import Cri
from .deb import DPKG_FORMAT, InstalledPackage, parse_installed
from .device import ALL_DEVICES, Device, parse_devices
from .net import Endpoint, pod_netns_command

from .engine import inventory as inv
from .engine.ansible import AnsibleError, Runner
from .engine.kube import Client as KubeClient
from .engine.kube import KubeError, ListOptions, Ref, StatusError, applyable, count_states, decode, format_counts
from .engine.kube import is_not_found
from .engine.proc import background, timestamp
from .engine.ssh import Client as SSHClient

T = TypeVar("T")

Duration: TypeAlias = str | int | float
OnTimeout: TypeAlias = Literal["raise", "return"]

_DURATION = re.compile(r"(\d+(?:\.\d+)?)(ms|h|m|s)")
_UNIT_SECONDS = {"h": 3600.0, "m": 60.0, "s": 1.0, "ms": 0.001}

log = logging.getLogger("ktest_api")


def seconds(value: Duration) -> float:
    """Returns a duration param in seconds. The param is "1h30m", "90s", "250ms" or a number of seconds."""
    if isinstance(value, (int, float)):
        return float(value)
    text = value.strip()
    try:
        return float(text)
    except ValueError:
        pass
    parts = _DURATION.findall(text)
    if not parts or "".join(n + u for n, u in parts) != text:
        raise ValueError(f"not a duration: {value!r}")
    return sum(float(n) * _UNIT_SECONDS[u] for n, u in parts)


def _name(node: "Node | str") -> str:
    if isinstance(node, str):
        return node
    return node.name


def _replace_paths(path: str) -> tuple[str, str]:
    """The quoted paths of the new file and of the original that replace_file uses for `path`."""
    d, base = os.path.split(path)
    return shlex.quote(os.path.join(d, f".{base}.ktest-new")), shlex.quote(os.path.join(d, f".{base}.ktest-orig"))


RESTORE_DELETE_WAIT = 600.0  # seconds: the longest time that an undo waits until a deleted object is gone


def _path(p: str) -> str:
    """The absolute path, with ~ expanded."""
    return os.path.abspath(os.path.expanduser(p))


def _is_local(path: str) -> bool:
    """True if the path is relative and stays inside its directory."""
    if path == "" or os.path.isabs(path) or "\x00" in path:
        return False
    clean = os.path.normpath(path)
    return clean != ".." and not clean.startswith("../")


def _optional_name(node: "Node | str | None") -> str | None:
    if not node:
        return None
    return _name(node)


class WaitTimeout(KtestError, TimeoutError):
    """A wait runs out of time. .result.state holds the last state that the wait saw."""

    def __init__(self, what: str, result: "WaitResult") -> None:
        super().__init__(
            f"{what} not reached after {result.elapsed:.0f}s; last state: {json.dumps(result.state)[:1000]}"
        )
        self.result = result


@dataclass(frozen=True)
class Process:
    pid: int
    ppid: int
    age: float  # the seconds since the process started
    comm: str
    state: str = ""  # as the STAT column of ps: R running, S sleeping, D uninterruptible, Z zombie, ...
    args: str = ""  # the command line


@dataclass(frozen=True)
class JournalBoot:
    index: int  # the value for journal(boot=...): 0 is the current boot, -1 the boot before, ...
    boot_id: str
    first_entry: float  # the Unix time in seconds of the first journal entry of the boot
    last_entry: float  # the Unix time in seconds of the last journal entry of the boot


@dataclass(frozen=True)
class Filesystem:
    source: str  # the device, for example /dev/sda1
    kind: str  # the filesystem type, for example ext4
    size: int  # bytes
    used: int  # bytes
    available: int  # bytes
    inodes: int
    inodes_used: int
    mount: str  # the mount point


@dataclass(frozen=True)
class Certificate:
    path: str
    subject: str
    issuer: str
    not_after: float  # the Unix time in seconds when the certificate ends


def utc_seconds(text: str, fmt: str) -> float:
    """The Unix time of a UTC time in the format fmt."""
    return datetime.datetime.strptime(text, fmt).replace(tzinfo=datetime.UTC).timestamp()


def parse_journal_boots(text: str) -> "list[JournalBoot]":
    """The boots in the output of `TZ=UTC journalctl --list-boots`, for example
    `-1 60b6b271... Sun 2026-12-13 21:54:54 UTC Sun 2026-12-13 23:33:10 UTC`. A newer journalctl
    prints a header line first."""
    boots = []
    for line in text.splitlines():
        f = line.split()
        if len(f) == 10 and f[0] != "IDX":
            first, last = " ".join(f[2:6]), " ".join(f[6:10])
            fmt = "%a %Y-%m-%d %H:%M:%S UTC"
            boots.append(JournalBoot(int(f[0]), f[1], utc_seconds(first, fmt), utc_seconds(last, fmt)))
    return boots


DF_FIELDS = "source,fstype,size,used,avail,itotal,iused,target"


def parse_df(text: str) -> "list[Filesystem]":
    """The filesystems in the output of `df -B1 --output=<DF_FIELDS>`. The mount point is the last field."""
    found = []
    for line in text.splitlines()[1:]:
        source, kind, size, used, avail, inodes, iused, mount = line.split(None, 7)
        num = [0 if v == "-" else int(v) for v in (size, used, avail, inodes, iused)]
        found.append(Filesystem(source, kind, *num, mount))
    return found


def parse_x509(path: str, text: str) -> Certificate:
    """The certificate in the output of `openssl x509 -noout -subject -issuer -enddate`."""
    fields = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
    end = utc_seconds(" ".join(fields["notAfter"].split()), "%b %d %H:%M:%S %Y GMT")
    return Certificate(path, fields["subject"].strip(), fields["issuer"].strip(), end)


class Handle:
    """A change, with the old state in memory. undo() restores the old state now. A second undo()
    does nothing. Nothing calls undo() unless the caller calls it. If the process stops, the handle
    is lost."""

    def __init__(self, restore: Callable[[], None] | None = None) -> None:
        self._restore = restore

    def undo(self) -> None:
        """Restore the state from before the change.

        Raises KtestError if the restore fails. Then a second undo() tries again."""
        if self._restore is not None:
            self._restore()
            self._restore = None


def inverse_merge(old: JSONValue, patch: JSONValue) -> JSONValue:
    """Returns the JSON merge patch that sets the values that `patch` changes back to their values in
    `old` (RFC 7386). A key that was not in `old` gets null: the merge patch removes it."""
    if not isinstance(patch, dict):
        return copy.deepcopy(old)
    before = old if isinstance(old, dict) else {}
    back: dict[str, JSONValue] = {}
    for key, value in patch.items():
        if key not in before:
            back[key] = inverse_merge({}, value) if isinstance(value, dict) else None
        elif isinstance(value, dict) and isinstance(before[key], dict):
            back[key] = inverse_merge(before[key], value)
        else:
            back[key] = copy.deepcopy(before[key])
    return back


@dataclass
class Result:
    rc: int
    stdout: str
    stderr: str
    duration: float

    @property
    def ok(self) -> bool:
        return self.rc == 0

    def json(self) -> Json:
        """Returns stdout as a JSON object with typed reads, for example .json().objs("items"). Use it
        for crictl -o json, kubectl -o json and similar commands.

        Raises ValueError if stdout is not JSON. Raises JSONError if stdout is not a JSON object."""
        return Json(get_dict(loads(self.stdout)))

    def json_list(self) -> "builtins.list[Json]":
        """Returns stdout as a JSON list of objects (ip -j, tc -j, nft -j). Empty output gives []."""
        return [Json(get_dict(item)) for item in get_list(loads(self.stdout or "[]"))]

    def lines(self) -> list[str]:
        """Returns the lines of stdout that are not empty, without the leading and trailing spaces."""
        return [line.strip() for line in self.stdout.splitlines() if line.strip()]


@dataclass
class Boot:
    """A completed reboot: the boot ID changed (the engine makes sure of it). The times are UTC
    (RFC 3339)."""

    node: str
    old_boot_id: str
    new_boot_id: str
    issued_at: str  # the time when the reboot method returned
    down_at: str | None  # the time when ktest-api saw the node go down (None: it did not see it)
    up_at: str  # the time when the node answered with the new boot ID


@dataclass
class WaitResult:
    ok: bool
    elapsed: float
    state: JSONValue

    def __bool__(self) -> bool:
        return self.ok


@dataclass
class JournalEntry:
    t: float  # the seconds since the boot
    unit: str
    message: str
    wall: float = 0.0  # the Unix time in seconds
    identifier: str = ""  # SYSLOG_IDENTIFIER


# The wall-clock margin in seconds for since/until in seconds since the boot. NTP can change the
# clock after the boot. Thus journalctl gets a wider window, and Python cuts on the monotonic time.
CLOCK_MARGIN = 120.0

# A time for node.journal(since=, until=): the seconds since the boot, an exact datetime, or a
# journalctl time string.
JournalTime: TypeAlias = float | datetime.datetime | str


def journalctl_args(
    boot: int | None = 0,
    units: list[str] | None = None,
    kernel: bool = False,
    grep: str | None = None,
    since: "JournalTime | None" = None,
    until: "JournalTime | None" = None,
    priority: str | None = None,
    identifiers: list[str] | None = None,
    fields: dict[str, str] | None = None,
    boot_wall: float | None = None,
) -> list[str]:
    """Returns the journalctl command for node.journal(). Seconds since the boot need boot_wall.

    Raises InvalidValue for a unit, a priority or a time string of a wrong form."""
    cmd: list[str] = [
        "journalctl",
        "-o",
        "json",
        "--no-pager",
        "--output-fields=MESSAGE,_SYSTEMD_UNIT,SYSLOG_IDENTIFIER",
    ]
    if boot is not None:
        cmd += ["-b", str(boot)]
    if kernel:
        cmd.append("-k")
    for u in units or []:
        cmd += ["-u", _values.unit_name(u)]
    for i in identifiers or []:
        cmd += ["-t", i]
    if priority:
        cmd += ["-p", _values.priority(priority)]
    if grep:
        cmd += ["--case-sensitive=true", "-g", grep]
    for flag, value, margin in (("--since", since, -CLOCK_MARGIN), ("--until", until, CLOCK_MARGIN)):
        if isinstance(value, str):
            cmd.append(f"{flag}={_values.journal_time(value)}")
        elif isinstance(value, datetime.datetime):
            # Unix seconds: the time zone of the node has no effect. Python cuts at the exact time.
            cmd.append(f"{flag}=@{math.floor(value.timestamp()) if margin < 0 else math.ceil(value.timestamp())}")
        elif value is not None:
            assert boot_wall is not None
            cmd.append(f"{flag}=@{max(0, int(boot_wall + value + margin))}")
    for k, v in (fields or {}).items():
        cmd.append(f"{k}={v}")
    return cmd


@dataclass
class Journal:
    """The matching journal entries of one boot."""

    matched: int = 0
    entries: list[JournalEntry] = field(default_factory=list)
    groups: dict[str, int] = field(default_factory=dict)

    @property
    def first(self) -> float | None:
        if not self.entries:
            return None
        return self.entries[0].t


@dataclass
class Unit:
    """The state of a systemd unit, and its milestones in seconds since the boot (None: never)."""

    name: str
    active_state: str
    sub_state: str
    result: str
    restarts: int
    activating: float | None  # the start of the activation
    main_started: float | None
    active: float | None
    deactivating: float | None  # the start of the stop
    inactive: float | None


@dataclass
class BootTimeline:
    """The milestones of the current boot of the node, all in seconds since the boot."""

    boot_id: str
    uptime: float
    userspace: float | None
    boot_finished: float | None
    units: dict[str, Unit]
    failed: list[str]
    files: dict[str, float | None]
    processes: dict[str, float | None]

    def since(self, start: float | None, end: float | None) -> float | None:
        if start is None or end is None:
            return None
        return end - start


@dataclass
class Pod(Endpoint):
    """A pod as the API reports it. It is also a network endpoint. run() runs in the network
    namespace of the pod. The command enters the namespace from the node of the pod, with the tools of
    the node (see ktest_api.net)."""

    namespace: str
    name: str
    uid: str
    node: str | None
    phase: str
    state: str  # as the STATUS column of kubectl
    ready: bool  # True if each container is ready
    restarts: int
    deleting: bool
    ips: list[str]  # status.podIPs: the IP addresses of the pod (IPv4 and IPv6); empty before it has one
    raw: Json
    _nodes: "Nodes | None" = field(default=None, compare=False, repr=False)  # None: the pod cannot run commands

    @classmethod
    def from_raw(cls, raw: Json, nodes: "Nodes | None" = None) -> "Pod":
        """The pod of an API object. Without nodes, run() raises KtestError."""
        main = raw.objs("status", "containerStatuses")
        statuses = raw.objs("status", "initContainerStatuses") + main
        deleting = bool(raw.str("metadata", "deletionTimestamp", default=""))
        phase = raw.str("status", "phase", default="Unknown")
        state = "Terminating" if deleting else phase
        if not deleting:
            for s in statuses:
                reason = s.str("state", "waiting", "reason", default="") if s.obj("state").get("waiting") else ""
                if reason:
                    state = reason
                    break
        return cls(
            namespace=raw.str("metadata", "namespace", default=""),
            name=raw.str("metadata", "name", default=""),
            uid=raw.str("metadata", "uid", default=""),
            node=raw.str("spec", "nodeName", default=None),
            phase=phase,
            state=state,
            ready=bool(main) and all(s.bool("ready", default=False) for s in main),
            restarts=sum(s.int("restartCount", default=0) for s in statuses),
            deleting=deleting,
            ips=[p.str("ip") for p in raw.objs("status", "podIPs")],
            raw=raw,
            _nodes=nodes,
        )

    @override
    @property
    def host(self) -> str:
        if not self.node:
            raise LookupError(f"pod {self.namespace}/{self.name} is not scheduled on a node")
        return self.node

    @override
    @property
    def label(self) -> str:
        return f"{self.namespace}/{self.name}"

    @property
    def runtime_uid(self) -> str:
        """The UID of the pod in the container runtime (node.cri).

        For a static pod, the API shows a mirror pod with a different UID. The runtime UID is in the
        annotation kubernetes.io/config.mirror of the mirror pod. For other pods, the two UIDs are equal."""
        return self.raw.str("metadata", "annotations", "kubernetes.io/config.mirror", default=self.uid)

    @override
    def run(
        self, cmd: str, sudo: bool = True, timeout: Duration = 60, stdin: str | None = None, check: bool = True
    ) -> "Result":
        """Run a command in the network namespace of the pod, on its node, with the tools of the node.
        The command enters the namespace with nsenter, which needs root: thus the default is
        sudo=True.

        Raises CommandFailed if check=True and the exit code is not 0."""
        if self._nodes is None:
            raise KtestError(f"pod {self.label} has no SSH access to its node: get it from Platform.k8s.pods()")
        res = self._nodes.get(self.host).run(
            pod_netns_command(self.uid, cmd), sudo=sudo, timeout=timeout, stdin=stdin, check=False
        )
        if check and not res.ok:
            raise CommandFailed(self.label, cmd, res)
        return res

    @property
    def running(self) -> bool:
        """True if the phase is Running, each container is ready, and the pod is not being deleted."""
        return self.phase == "Running" and self.ready and not self.deleting


# The default start of node.reboot(): systemctl reboot over SSH. The reboot starts two seconds later,
# so that the SSH session ends first.
SSH_REBOOT = "systemd-run --quiet --on-active=2 --timer-property=AccuracySec=1s systemctl reboot"


def _start_name(fn: Callable[[], object]) -> str:
    """The name of a reboot start in the log: the qualified name of the function."""
    return str(getattr(fn, "__qualname__", None) or repr(fn))


# Kernel messages that tell of a common problem: hung tasks, OOM kills, kernel bugs, lockups, segfaults,
# disk errors and a full conntrack table. A regular expression for journal(kernel=True, grep=...).
KERNEL_PROBLEMS = (
    r"blocked for more than|hung_task|Out of memory|oom-kill|Killed process|Oops|BUG:|soft lockup"
    r"|hard LOCKUP|Call Trace|segfault|I/O error|EXT4-fs error|XFS.*error|nf_conntrack: table full"
    r"|NETDEV WATCHDOG"
)


def parse_iptables_save(text: str) -> dict[str, list[str]]:
    """The rules of iptables-save output for one table, by chain."""
    chains: dict[str, list[str]] = {}
    for line in text.splitlines():
        if line.startswith(":"):
            chains.setdefault(line[1:].split(" ", 1)[0], [])
        elif line.startswith("-A "):
            chain, _, rule = line[3:].partition(" ")
            chains.setdefault(chain, []).append(rule)
    return chains


class Node(Endpoint):
    """A node of the site. It is also a network endpoint: its host network namespace (see ktest_api.net)."""

    def __init__(self, spec: inv.Node, nodes: "Nodes") -> None:
        self.name: str = spec.name  # the Kubernetes name, if the node is in the cluster
        self.address: str = spec.address
        self.inventory_name: str = spec.inventory_name or spec.name  # the name in the inventory, for example an IP
        self.user: str | None = spec.user or None
        self.in_cluster: bool = spec.in_cluster
        self.cri = Cri(self)  # the container runtime of the node, through crictl (ktest_api.cri)
        self._spec = spec
        self._nodes = nodes

    def _k8s(self) -> "Kubernetes":
        """The cluster of the node.

        Raises KtestError if the nodes have no cluster (Nodes without kubernetes=)."""
        k = self._nodes.kubernetes
        if k is None:
            raise KtestError(f"node {self.name}: no Kubernetes cluster: give Nodes(kubernetes=...), or use a Platform")
        return k

    @override
    def __repr__(self) -> str:
        return f"Node({self.name})"

    # The groups and the vars come from the Ansible inventory (Nodes(inventory=...)).
    # ktest-api reads the inventory one time, when a caller first asks.

    @property
    def inventory_host(self) -> str | None:
        """The name of this node in the Ansible inventory, or None if the inventory does not have it.
        The inventory host is the one with the inventory name, the Kubernetes name or the address of
        the node, or with an ansible_host that is the name or the address."""
        hosts = self._nodes.inventory_data().obj("hosts")
        for key in (self.inventory_name, self.name, self.address):
            if key in hosts:
                return key
        for key in hosts:
            if hosts.obj(key, "hostvars").get("ansible_host") in (self.name, self.address):
                return key
        return None

    @property
    def groups(self) -> list[str]:
        """The inventory groups of this node, also through child groups. The list does not contain
        "all". The list is empty if the node is not in the inventory."""
        host = self.inventory_host
        return self._nodes.inventory_data().obj("hosts", host).strs("groups") if host else []

    @property
    def hostvars(self) -> Json:
        """The variables of the node, as a play sees hostvars[node]. The variables of the node replace
        those of its groups and of "all".

        Raises KeyError if the node is not in the inventory."""
        host = self.inventory_host
        if host is None:
            raise KeyError(f"node {self.name} is not in the Ansible inventory")
        return copy.deepcopy(self._nodes.inventory_data().obj("hosts", host, "hostvars"))

    @override
    @property
    def host(self) -> str:
        return self.name

    @override
    def host_node(self) -> "Node":
        return self

    def devices(self) -> builtins.list[Device]:
        """The devices behind the interfaces of the node (from /sys/class/net/*/device), one entry for
        each device. Interfaces with no device (veth, bridge, vxlan, lo) add nothing."""
        return parse_devices(self, self.run(["sh", "-c", ALL_DEVICES, "sh"]).stdout)

    def ofed_version(self) -> str | None:
        """The version of the installed Mellanox OFED (ofed_info -s), for example
        "MLNX_OFED_LINUX-5.8-1.1.2.1". Returns None if OFED is not installed."""
        res = self.run(["ofed_info", "-s"], check=False)
        if res.ok:
            return res.stdout.strip().rstrip(":")
        if res.rc == 127 or "not found" in res.stderr:
            return None
        raise CommandFailed(self.name, "ofed_info -s", res)

    @override
    @property
    def label(self) -> str:
        return self.name

    @override
    def run(
        self,
        cmd: str | list[str],
        sudo: bool = False,
        timeout: Duration = 60,
        stdin: str | bytes | None = None,
        check: bool = True,
        cwd: str = "",
    ) -> Result:
        """Run a command on the node over SSH, as it is: as the SSH user, or under sudo with
        sudo=True. A str runs in sh. A list is an exact command with no shell, for example
        ["iptables-save", "-t", "nat"]: under sudo, a sudoers rule can allow exactly that command.
        With cwd, the command runs in that directory of the node. A relative cwd, and "~" or
        "~/...", is relative to the home directory of the SSH user (also with sudo=True).
        With check=False, the caller examines .rc.

        Raises ValueError for a list with cwd. Raises KtestError if cwd is not a directory on the
        node. Raises CommandFailed if check=True and the exit code is not 0."""
        if isinstance(cmd, list):
            if cwd:
                raise ValueError("an exact command (a list) has no cwd: it runs with no shell")
            res = self._exec(cmd, sudo, timeout, stdin)
            if check and not res.ok:
                raise CommandFailed(self.name, shlex.join(cmd), res)
            return res
        full = cmd
        marker = f"ktest-api: {cwd} is not a directory on {self.name}"
        if cwd:
            where = "." if cwd == "~" else cwd.removeprefix("~/")  # the command starts in the home directory
            full = f"cd -- {shlex.quote(where)} 2>/dev/null || {{ echo {shlex.quote(marker)} >&2; exit 1; }}\n{cmd}"
        res = self._exec(full, sudo, timeout, stdin)
        if cwd and res.rc == 1 and res.stderr.strip() == marker:
            raise KtestError(marker.removeprefix("ktest-api: "))
        if check and not res.ok:
            raise CommandFailed(self.name, cmd, res)
        return res

    def _exec(self, cmd: str | list[str], sudo: bool, timeout: Duration, stdin: str | bytes | None) -> Result:
        n = self._nodes
        res = n.ssh.run(n.ctx.with_timeout(seconds(timeout)), self._spec, cmd, sudo, stdin or "")
        return Result(res.rc, res.stdout, res.stderr, res.duration)

    def boot_id(self) -> str:
        """The boot ID of the node, from /proc/sys/kernel/random/boot_id.

        Raises KtestError if the node does not answer."""
        n = self._nodes
        return n.ssh.boot_id(n.ctx.with_timeout(30), self._spec)

    def reachable(self, timeout: Duration = 30) -> bool:
        """True if the node answers over SSH now. False while the node is down or reboots."""
        try:
            return self.run("true", sudo=False, timeout=timeout, check=False).ok
        except KtestError:
            return False

    def reboot(self, via: Callable[[], object] | None = None, timeout: Duration = "15m") -> Boot:
        """Reboot the node in three steps:
        1. ktest-api reads the boot ID.
        2. via() starts the reboot. It returns when the reboot is started, and raises an exception
           if the reboot did not start. Default: systemctl reboot over SSH, under sudo.
        3. ktest-api waits for a new boot ID.
        Returns the Boot when the node answers with a new boot ID. It does not ask for a
        confirmation, and it does not check the other nodes. For example:
            node.reboot(via=lambda: osb.cold_boot(node))
            node.reboot(via=lambda: subprocess.run(["./bmc-cycle.sh", node.address], check=True))

        Raises KtestError if the boot ID cannot be read before the reboot, or if the node does not come
        back with a new boot ID in `timeout`. An exception of via() goes to the caller."""
        name = _start_name(via) if via else "ssh"
        try:
            old = self.boot_id()
        except KtestError as e:
            raise KtestError(f"reading the boot ID of {self.name} before the reboot: {e}") from e
        requested = time.time()
        deadline = time.monotonic() + seconds(timeout)
        log.info("rebooting %s via %s (boot_id %s)", self.name, name, old)
        if via is None:
            self.run(SSH_REBOOT, timeout=60, sudo=True)
        else:
            via()
        issued = timestamp()
        down: str | None = None
        while True:
            try:
                new = self.boot_id()
            except KtestError:
                if down is None:
                    down = timestamp()
                    log.info("%s is down", self.name)
            else:
                if new != old:
                    after = time.time() - requested
                    log.info("%s is back with boot_id %s, %.0fs after the request", self.name, new, after)
                    return Boot(self.name, old, new, issued, down, timestamp())
            if time.monotonic() > deadline:
                raise KtestError(
                    f"reboot of {self.name}: boot ID still {old} after {seconds(timeout):g}s"
                    f" (down seen: {'yes' if down else 'no'})"
                )
            time.sleep(3)

    def pull(self, remote: str, local: str, timeout: Duration = 300) -> None:
        """Copy the files in the node directory `remote` to the local directory `local` (tar over SSH,
        as root). Only regular files inside `remote` are copied.

        Raises CommandFailed if tar fails on the node."""
        n = self._nodes
        res = n.ssh.run(n.ctx.with_timeout(seconds(timeout)), self._spec, ["tar", "-C", remote, "-cf", "-", "."], True)
        if res.rc != 0:
            raise CommandFailed(self.name, f"tar -C {remote} -cf - .", Result(res.rc, "", res.stderr, res.duration))
        os.makedirs(local, exist_ok=True)
        with tarfile.open(fileobj=io.BytesIO(res.raw_stdout), mode="r:") as tar:
            for member in tar:
                name = os.path.normpath(member.name)
                f = tar.extractfile(member) if member.isreg() and _is_local(name) else None
                if f is None:
                    continue
                path = os.path.join(local, name)
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "wb") as out:
                    out.write(f.read())

    def replace_file(self, path: str, content: bytes, mode: str = "0644") -> Handle:
        """Replace the file at `path` with `content`, as root. ktest-api writes the new file next to
        `path` and renames it to `path`. Thus a running program does not change ("Text file busy"),
        and no reader sees a partial file. The original file stays on the node as a hard link
        (.<name>.ktest-orig). handle.undo() and restore_file(path) move it back.

        Raises CommandFailed if a file is mounted over `path`, or if the original of an earlier
        replace_file is still there (call restore_file first)."""
        q = shlex.quote(path)
        new, orig = _replace_paths(path)
        self.run(
            f"if grep -q ' {path} ' /proc/self/mountinfo; then echo 'a file is mounted over {path}' >&2;"
            f" exit 3; fi\nif [ -e {orig} ]; then echo '{orig} exists: an earlier replace_file of"
            f" {path} is not restored (call restore_file)' >&2; exit 3; fi",
            sudo=True,
        )
        sha = hashlib.sha256(content).hexdigest()
        try:
            self.run(
                f"set -e\nbase64 -d > {new}\nchmod {mode} {new}\necho '{sha}  {new}' | sha256sum -c >/dev/null",
                stdin=base64.b64encode(content).decode(),
                timeout=300,
                sudo=True,
            )
            self.run(f"set -e\nln {q} {orig}\nmv -f {new} {q}", sudo=True)
        finally:
            self.run(f"rm -f {new}", sudo=True, check=False)
        return Handle(lambda: self.restore_file(path))

    def restore_file(self, path: str) -> None:
        """Move the original of an earlier replace_file back to `path`, as root. If there is no
        original, do nothing. Thus a cleanup can call it in each case.

        Raises CommandFailed if the move fails."""
        new, orig = _replace_paths(path)
        self.run(f"rm -f {new}\nif [ -e {orig} ]; then mv -f {orig} {shlex.quote(path)}; fi", sudo=True)

    def file(self, path: str, sudo: bool = True) -> str | None:
        """The content of the file, or None if the file does not exist. It changes nothing. A sysctl
        is also a file: node.file("/proc/sys/net/ipv4/ip_forward"). It reads under sudo. With
        sudo=False, it reads as the SSH user.

        Raises CommandFailed if the file exists but ktest-api cannot read it."""
        res = self.run(["cat", "--", path], check=False, sudo=sudo)
        if res.ok:
            return res.stdout
        if self.run(["test", "-e", path], check=False, sudo=sudo).rc == 1:
            return None
        raise CommandFailed(self.name, f"cat {path}", res)

    def has_file(self, path: str) -> bool:
        """True if the path exists on the node (a file, a directory or a different type).

        Raises CommandFailed if `test -e` itself fails (exit code 2 or more)."""
        res = self.run(["test", "-e", path], check=False, sudo=True)
        if res.rc not in (0, 1):
            raise CommandFailed(self.name, f"test -e {path}", res)
        return res.ok

    def real_path(self, path: str, sudo: bool = True) -> str | None:
        """The absolute path with no symlinks, "." or "..", or None if the path does not exist. It runs
        the exact command `realpath -e -- <path>` under sudo. With sudo=False, it runs as the SSH user.

        Raises CommandFailed if realpath fails for another reason, for example no access."""
        res = self.run(["realpath", "-e", "--", path], check=False, sudo=sudo)
        if res.ok:
            return res.stdout.strip()
        if "No such file" in res.stderr:
            return None
        raise CommandFailed(self.name, f"realpath -e -- {path}", res)

    def packages(self, pattern: str = "*") -> "builtins.list[InstalledPackage]":
        """The packages that dpkg has installed on the node, whose names match the glob pattern (as
        dpkg-query -W takes it, for example "kube*"). Empty if none match. Needs no sudo.

        Raises InvalidValue if the pattern is not a package name or glob. Raises CommandFailed if
        dpkg-query fails, for example if the node has no dpkg."""
        cmd = ["dpkg-query", "-W", "-f", DPKG_FORMAT, "--", _values.package_pattern(pattern)]
        res = self.run(cmd, check=False)
        if res.rc not in (0, 1):  # 1: no package matches the pattern
            raise CommandFailed(self.name, shlex.join(cmd), res)
        return parse_installed(res.stdout)

    def package(self, name: str) -> "InstalledPackage | None":
        """The installed package with this name (or name:arch), or None if it is not installed.

        Raises InvalidValue if name is not a package name. Raises CommandFailed if dpkg-query fails,
        for example if the node has no dpkg."""
        found = self.packages(_values.package_name(name))
        return next((p for p in found if name in (p.name, f"{p.name}:{p.arch}")), None)

    def package_of(self, path: str) -> str | None:
        """The name of the installed package that has the file at path, or None if no package has
        it. dpkg knows the path as the package lists it: with a merged /usr, ask for /usr/bin/x, not
        /bin/x.

        Raises CommandFailed if dpkg-query fails for another reason than "no package"."""
        cmd = ["dpkg-query", "-S", "--", path]
        res = self.run(cmd, check=False)
        if res.rc not in (0, 1):
            raise CommandFailed(self.name, shlex.join(cmd), res)
        for line in res.lines():
            names, _, found = line.rpartition(": ")
            if found == path and not names.startswith("diversion "):
                return names.split(", ")[0]
        return None

    def package_files(self, name: str) -> "builtins.list[str] | None":
        """The paths that the installed package has, as dpkg lists them (directories included), or
        None if the package is not installed.

        Raises InvalidValue if name is not a package name. Raises CommandFailed if dpkg-query fails
        for another reason than "not installed"."""
        cmd = ["dpkg-query", "-L", "--", _values.package_name(name)]
        res = self.run(cmd, check=False)
        if res.rc == 1:
            return None
        if res.rc != 0:
            raise CommandFailed(self.name, shlex.join(cmd), res)
        return [line for line in res.lines() if line not in ("", "/.")]

    def processes(self, comm: str) -> "builtins.list[Process]":
        """The processes whose command name (comm, at most 15 characters) matches the regexp `comm`.
        For example: node.processes(r"^(iptables|ip6tables|portmap)$")."""
        pattern = re.compile(comm)
        found: builtins.list[Process] = []
        # comm has at most 15 characters, but it can contain spaces: ps pads it to 15.
        for line in self.run("ps -eo pid=,ppid=,etimes=,stat=,comm:15=,args=", sudo=False).lines():
            pid, ppid, age, state, rest = line.split(None, 4)
            name, cmdline = rest[:15].rstrip(), rest[15:].strip()
            if pattern.search(name):
                found.append(Process(int(pid), int(ppid), float(age), name, state, cmdline))
        return found

    def iptables(self, table: Table = "filter") -> dict[str, "builtins.list[str]"]:
        """The IPv4 iptables rules of one table, by chain, in the order of iptables-save. A chain
        without rules has an empty list. A rule is the text after "-A <chain> ". It runs the exact
        command `iptables-save -t <table>` under sudo.

        Raises InvalidValue if table is not an iptables table. Raises CommandFailed if iptables-save
        fails."""
        return parse_iptables_save(self.run(["iptables-save", "-t", _values.table(table)], sudo=True).stdout)

    def kernel_problems(self, boot: int | None = 0, max_entries: int = 500, sudo: bool = True) -> "Journal":
        """The kernel messages that match KERNEL_PROBLEMS. It is a short form of
        journal(kernel=True, grep=KERNEL_PROBLEMS, boot=boot, ...). Use journal() for other messages
        or for a time range around a problem.

        Raises CommandFailed if journalctl fails."""
        return self.journal(grep=KERNEL_PROBLEMS, boot=boot, kernel=True, max_entries=max_entries, sudo=sudo)

    def journal_boots(self, sudo: bool = True) -> "builtins.list[JournalBoot]":
        """The boots in the journal of the node, oldest first, as `journalctl --list-boots`. The index
        of a boot is the value for journal(boot=...). It reads under sudo, as journal(). With
        sudo=False, a user in the group systemd-journal can read it.

        Raises CommandFailed if journalctl fails."""
        cmd = ["env", "TZ=UTC", "journalctl", "--list-boots", "--no-pager"]
        return parse_journal_boots(self.run(cmd, sudo=sudo).stdout)

    def filesystems(self) -> "builtins.list[Filesystem]":
        """The mounted filesystems of the node, with their size and inodes (GNU df). Needs no sudo.

        Raises CommandFailed if df fails, for example if a mount does not answer."""
        return parse_df(self.run(["df", "-B1", f"--output={DF_FIELDS}"], sudo=False).stdout)

    def certificate(self, path: str, sudo: bool = True) -> Certificate | None:
        """The X.509 certificate in the file at path (PEM), or None if the file does not exist. It runs
        the exact command `openssl x509 -noout -subject -issuer -enddate -in <path>`. It reads under
        sudo, as file(). With sudo=False, it reads as the SSH user.

        Raises CommandFailed if openssl fails for another reason, for example no read access."""
        cmd = ["openssl", "x509", "-noout", "-subject", "-issuer", "-enddate", "-in", path]
        res = self.run(cmd, check=False, sudo=sudo)
        if not res.ok and "No such file" in res.stderr:
            return None
        if not res.ok:
            raise CommandFailed(self.name, shlex.join(cmd), res)
        return parse_x509(path, res.stdout)

    def pods(self) -> "builtins.list[Pod]":
        """The pods that the API schedules on this node, in all namespaces."""
        return self._k8s().pods(node=self)

    def k8s_object(self) -> Json | None:
        """The Node object of the API for this node, or None if the node is not in the cluster."""
        return self._k8s().get("v1", "Node", self.name)

    def cordon(self) -> Handle:
        """Stop new pods on the node (spec.unschedulable). handle.undo() sets the old value again."""
        return self._k8s().patch("v1", "Node", self.name, {"spec": {"unschedulable": True}})

    def uncordon(self) -> Handle:
        """Let new pods run on the node again. It does nothing if the node is not cordoned. Thus a
        cleanup can call it in each case. handle.undo() sets the old value again."""
        return self._k8s().patch("v1", "Node", self.name, {"spec": {"unschedulable": False}})

    def journal(
        self,
        units: list[str] | None = None,
        grep: str | None = None,
        group: str | None = None,
        boot: int | None = 0,
        kernel: bool = False,
        since: "JournalTime | None" = None,
        until: "JournalTime | None" = None,
        priority: str | None = None,
        identifiers: list[str] | None = None,
        fields: dict[str, str] | None = None,
        max_entries: int = 500,
        sudo: bool = True,
    ) -> Journal:
        """The journal entries of a boot (0: the current boot, -1: the previous boot, None: all boots).
        The times are in seconds since that boot. journalctl runs under sudo. With sudo=False, it runs
        as the SSH user: that user sees the whole journal only in the group systemd-journal or adm.

        journalctl applies the filters on the node, so only the matching entries come back:
        - units (-u), kernel (-k), identifiers (-t).
        - priority (-p), for example "err" or "0..3".
        - fields: {"_PID": "1234"} gives the match FIELD=value.
        - grep (-g). Python checks the regexp again. A journalctl without pattern support returns
          all entries, and Python applies the filter.
        since/until is one of these:
        - The seconds since that boot. The cut is exact. It needs a boot.
        - A datetime. The cut is exact. A datetime without a time zone is the local time of this machine.
        - A journalctl time string ("-5m", "2026-12-08 10:00:00"). It is the local time of the node,
          unless it ends in UTC.
        `group` counts the matches by the first capture group. `matched` counts all matches.
        `entries` holds the first max_entries.

        Raises ValueError if since/until is in seconds and boot is None."""
        base = None
        if isinstance(since, (int, float)) or isinstance(until, (int, float)):
            if boot is None:
                raise ValueError("since/until in seconds since boot need a boot (boot=None is all boots)")
            base = self._boot_wall(boot, sudo)
        cmd = journalctl_args(
            boot=boot,
            units=units,
            kernel=kernel,
            grep=grep,
            since=since,
            until=until,
            priority=priority,
            identifiers=identifiers,
            fields=fields,
            boot_wall=base,
        )
        res = self.run(cmd, timeout=300, check=False, sudo=sudo)
        if grep and res.rc != 0 and "pattern" in res.stderr.lower():  # a journalctl without PCRE2
            res = self.run(
                [a for a in cmd if a not in ("-g", grep, "--case-sensitive=true")],
                timeout=300,
                check=False,
                sudo=sudo,
            )
        pattern = re.compile(grep) if grep else None
        grouping = re.compile(group) if group else None
        lo = since if isinstance(since, (int, float)) else None
        hi = until if isinstance(until, (int, float)) else None
        wall_lo = since.timestamp() if isinstance(since, datetime.datetime) else None
        wall_hi = until.timestamp() if isinstance(until, datetime.datetime) else None
        out = Journal()
        for line in res.stdout.splitlines():
            try:
                e = json.loads(line)
            except json.JSONDecodeError:
                continue
            msg = e.get("MESSAGE", "")
            if isinstance(msg, list):
                msg = bytes(msg).decode(errors="replace")
            t = int(e.get("__MONOTONIC_TIMESTAMP", 0)) / 1e6
            wall = int(e.get("__REALTIME_TIMESTAMP", 0)) / 1e6
            if (lo is not None and t < lo) or (hi is not None and t > hi):
                continue
            if (wall_lo is not None and wall < wall_lo) or (wall_hi is not None and wall > wall_hi):
                continue
            if pattern and not pattern.search(msg):
                continue
            out.matched += 1
            if grouping:
                m = grouping.search(msg)
                if m:
                    key = m.group(0)
                    if m.groups():
                        key = m.group(1)
                    out.groups[key] = out.groups.get(key, 0) + 1
            if len(out.entries) < max_entries:
                out.entries.append(
                    JournalEntry(
                        t=round(t, 3),
                        unit=e.get("_SYSTEMD_UNIT", ""),
                        message=msg,
                        wall=wall,
                        identifier=e.get("SYSLOG_IDENTIFIER", ""),
                    )
                )
        return out

    def _boot_wall(self, boot: int, sudo: bool) -> float:
        """Returns the wall time (Unix seconds) at the start of a boot, from one of its journal entries."""
        res = self.run(
            ["journalctl", "-b", str(boot), "-n", "1", "-o", "json", "--output-fields=_BOOT_ID"],
            timeout=60,
            sudo=sudo,
        )
        e = json.loads(res.stdout.splitlines()[-1])
        return (int(e["__REALTIME_TIMESTAMP"]) - int(e["__MONOTONIC_TIMESTAMP"])) / 1e6

    def boot_timeline(
        self, units: list[str] | None = None, files: list[str] | None = None, processes: list[str] | None = None
    ) -> BootTimeline:
        """The boot milestones: from systemd (the start of a unit, the active state, the failed
        units), the time when a file appeared (mtime), and the start of the oldest process for each name."""
        names = [_values.unit_name(u) for u in units or []]
        head = self.run(
            "cat /proc/sys/kernel/random/boot_id; cut -d' ' -f1 /proc/uptime; awk '/^btime/ {print $2}' /proc/stat; "
            "systemctl show -p UserspaceTimestampMonotonic -p FinishTimestampMonotonic",
            check=True,
            sudo=True,
        ).stdout.splitlines()
        boot_id, uptime, btime = head[0], float(head[1]), int(head[2])
        manager = _props("\n".join(head[3:]))
        timeline = BootTimeline(
            boot_id=boot_id,
            uptime=uptime,
            userspace=_usec(manager.get("UserspaceTimestampMonotonic")),
            boot_finished=_usec(manager.get("FinishTimestampMonotonic")),
            units={},
            failed=[],
            files={},
            processes={},
        )
        if names:
            out = self.run(["systemctl", "show", "-p", _UNIT_PROPS, "--", *names], check=True, sudo=True).stdout
            timeline.units = {u.name: u for u in _units(out)}
        failed = self.run(
            "systemctl list-units --state=failed --plain --no-legend --no-pager", check=False, sudo=True
        ).stdout
        timeline.failed = [line.split()[0] for line in failed.splitlines() if line.strip()]
        for f in files or []:
            res = self.run(f"stat -c %Y {shlex.quote(f)}", check=False, sudo=True)
            timeline.files[f] = None
            if res.ok:
                timeline.files[f] = float(int(res.stdout) - btime)
        for name in processes or []:
            res = self.run(
                f"pid=$(pgrep -xo {shlex.quote(name)}) && awk '{{print $22}}' /proc/$pid/stat", check=False, sudo=True
            )
            timeline.processes[name] = None
            if res.ok and res.stdout.strip():
                timeline.processes[name] = int(res.stdout) / 100  # from clock ticks (USER_HZ 100) to seconds
        return timeline

    def unit_timeline(self) -> list[Unit]:
        """Every unit that started in the current boot, from the start of the boot to now, in the order of
        the start of its activation. These are the units of `systemd-analyze plot`, also the units that
        started after the boot finished (the plot stops there). Also the units that ran and stopped. The
        times are seconds since the boot. A unit that started more than one time shows its last start.
        systemd forgets a stopped unit that nothing needs, so that unit is not in the list. It needs
        no root."""
        listed = self.run(["systemctl", "list-units", "--all", "--plain", "--no-legend", "--no-pager"]).lines()
        names = [line.split()[0] for line in listed if line.strip()]
        out = self.run(["systemctl", "show", "-p", _UNIT_PROPS, "--", *names]).stdout
        started = [u for u in _units(out) if u.activating is not None or u.active is not None]
        return sorted(started, key=lambda u: (_first(u.activating, u.active), u.name))


def _props(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            out[key] = value
    return out


_UNIT_PROPS = (
    "Id,LoadState,ActiveState,SubState,Result,NRestarts,InactiveExitTimestampMonotonic,"
    "ExecMainStartTimestampMonotonic,ActiveEnterTimestampMonotonic,ActiveExitTimestampMonotonic,"
    "InactiveEnterTimestampMonotonic"
)


def _units(out: str) -> list[Unit]:
    """The units in the output of `systemctl show -p _UNIT_PROPS`. A unit that is not found is not in the list."""
    found = []
    for block in out.split("\n\n"):
        p = _props(block)
        if not p.get("Id") or p.get("LoadState") == "not-found":
            continue
        found.append(
            Unit(
                name=p["Id"],
                active_state=p.get("ActiveState", ""),
                sub_state=p.get("SubState", ""),
                result=p.get("Result", ""),
                restarts=int(p.get("NRestarts") or 0),
                activating=_usec(p.get("InactiveExitTimestampMonotonic")),
                main_started=_usec(p.get("ExecMainStartTimestampMonotonic")),
                active=_usec(p.get("ActiveEnterTimestampMonotonic")),
                deactivating=_usec(p.get("ActiveExitTimestampMonotonic")),
                inactive=_usec(p.get("InactiveEnterTimestampMonotonic")),
            )
        )
    return found


def _first(*values: float | None) -> float:
    """The first value that is not None, or 0."""
    return next((v for v in values if v is not None), 0.0)


def _usec(value: str | None) -> float | None:
    if not value or value == "0":
        return None
    return round(int(value) / 1e6, 3)


class NodeGroup(builtins.list[Node]):
    """A list of nodes that can run a function on all of them at the same time."""

    def run(self, fn: Callable[[Node], T]) -> builtins.list[T]:
        """Call fn(node) on each node at the same time, in one thread for each node. Return the
        results in the order of the nodes. Wait for all calls.

        If a call raises, raises the first exception in the order of the nodes. Its notes tell the
        other nodes that failed."""
        if not self:
            return []
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(self), thread_name_prefix="ktest-run") as pool:
            futures = [pool.submit(fn, node) for node in self]
            while not all(f.done() for f in futures):
                concurrent.futures.wait(futures, timeout=0.05)  # short waits: Ctrl-C reaches the main thread
        failed = [(node, f.exception()) for node, f in zip(self, futures) if f.exception() is not None]
        if failed:
            first = failed[0][1]
            assert first is not None
            first.add_note(f"failed on {len(failed)} of {len(self)} nodes: {', '.join(n.name for n, _ in failed)}")
            for node, error in failed[1:]:
                first.add_note(f"{node.name}: {error!r}")
            raise first
        return [f.result() for f in futures]


class Nodes:
    """The hosts of an Ansible inventory, over SSH. It holds one SSH master connection for each node
    until close().

        with ktest_api.Nodes("hosts.yaml", ssh_key="~/.ssh/id_ed25519") as hosts:
            hosts.get("worker-1").run("uname -r")

    inventory: an Ansible inventory file, INI or YAML. Its hosts are the nodes, with ansible_host
        (default: the host name), ansible_port, ansible_user, ansible_ssh_common_args and
        ansible_ssh_private_key_file. ansible-inventory reads it, so group_vars and host_vars apply. A
        host with ansible_connection=local is not a node.
    ssh_key: the private key for each node. Default: the SSH agent and ~/.ssh/config.
    user: the SSH user for each node. It replaces ansible_user. Default: ansible_user, then the user
        that ssh selects (~/.ssh/config, then the local login name).
    ssh_options: ssh -o options, for example ["ProxyJump=bastion", "StrictHostKeyChecking=yes"].
        They replace the defaults. Without StrictHostKeyChecking or UserKnownHostsFile, ssh does not
        check the host keys and does not record them.
    project_dir: the directory of ansible-inventory. Default: the directory of the inventory.
    kubernetes: the cluster of the nodes. Then a node that is in the cluster has its Kubernetes name
        (it matches by name or address), the Kubernetes questions of a node work (node.pods(),
        node.cordon()), and the pods of kubernetes.pods() can run commands (pod.run). The inventory
        name stays in node.inventory_name.

    A node command runs as the SSH user. With sudo=True, it runs under sudo (not for the user root).

    Raises KtestError if the inventory does not exist, if ansible-inventory cannot read it, or if the
    cluster does not answer."""

    def __init__(
        self,
        inventory: str,
        *,
        ssh_key: str | None = None,
        user: str | None = None,
        ssh_options: Sequence[str] = (),
        project_dir: str | None = None,
        kubernetes: "Kubernetes | None" = None,
    ) -> None:
        path = _path(inventory)
        if not os.path.exists(path):
            raise KtestError(f"no inventory at {inventory}")
        self.kubernetes = kubernetes
        self.ctx = background()
        self.ssh = SSHClient(_path(ssh_key) if ssh_key else "", list(ssh_options))
        self._runner = Runner(path, _path(project_dir) if project_dir else os.path.dirname(path))
        self._inventory_data: Json | None = None
        self._group_vars: Json | None = None
        self._lock = threading.Lock()
        discovered = kubernetes.discover() if kubernetes is not None else None
        specs = inv.inventory_nodes(path, "")
        self._nodes = sorted(
            (Node(inv.node(spec, user or "", discovered), self) for spec in specs), key=lambda n: n.name
        )
        self._sockets = tempfile.mkdtemp(prefix="ktest-api-")
        self.ssh.multiplex(self._sockets)
        atexit.register(self.close)
        if kubernetes is not None:
            kubernetes.nodes = self

    def inventory_data(self) -> Json:
        """The hosts of the inventory with their groups and hostvars: {"hosts": {host: {"groups",
        "hostvars"}}}. ansible-inventory runs one time, at the first call.

        Raises KtestError if ansible-inventory fails."""
        with self._lock:  # the nodes can ask from many threads at the same time
            if self._inventory_data is None:
                self._inventory_data = Json(self._runner.inventory())
            return self._inventory_data

    def close(self) -> None:
        """Stop the local SSH master processes. It changes nothing on the nodes. A second close() does
        nothing."""
        if not self._sockets:
            return
        try:
            self.ssh.close_masters([n._spec for n in self._nodes])  # pylint: disable=protected-access
        finally:
            shutil.rmtree(self._sockets, ignore_errors=True)
            self._sockets = ""

    def __enter__(self) -> "Nodes":
        return self

    def __exit__(self, kind: type[BaseException] | None, value: BaseException | None, tb: TracebackType | None) -> None:
        self.close()

    def __iter__(self) -> Iterator[Node]:
        return iter(self._nodes)

    def __len__(self) -> int:
        return len(self._nodes)

    def __getitem__(self, index: int) -> Node:
        return self._nodes[index]

    def run(self, fn: Callable[[Node], T]) -> builtins.list[T]:
        """Call fn(node) on each node at the same time (see NodeGroup.run)."""
        return NodeGroup(self._nodes).run(fn)

    def get(self, name: str) -> Node:
        """The node with this Kubernetes name, inventory name or address.

        Raises KeyError if no node has it."""
        for n in self._nodes:
            if name in (n.name, n.inventory_name, n.address):
                return n
        raise KeyError(f"no node {name!r}; nodes: {[n.name for n in self._nodes]}")

    def others(self, node: "Node | str") -> NodeGroup:
        """All nodes, except this one."""
        return NodeGroup(n for n in self._nodes if n.name != _name(node))

    def group_vars(self, name: str) -> Json | None:
        """Returns the vars of the inventory group `name`, as group_vars/<name>.yml and the inventory set them.

        The vars of the hosts and of other groups are not merged in. "all" gives the vars for each host.
        Templates are not rendered. Returns None if the inventory has no group with that name.
        node.hostvars gives the merged vars of one node."""
        with self._lock:
            if self._group_vars is None:
                self._group_vars = Json(self._runner.group_vars())
            found = self._group_vars
        return copy.deepcopy(found.obj(name)) if name in found else None

    def group(self, name: str) -> NodeGroup:
        """The nodes in an inventory group, sorted by name. t.nodes.group("workers")[0] selects one
        node.

        Raises KtestError if the group has no node."""
        found = NodeGroup(sorted((n for n in self._nodes if name in n.groups), key=lambda n: n.name))
        if not found:
            groups = sorted({g for n in self._nodes for g in n.groups})
            raise KtestError(f"no node in the inventory group {name!r} (groups: {', '.join(groups) or 'none'})")
        return found


def _plain_map(m: Mapping[str, JSONInput] | None) -> JSON | None:
    """Returns a mapping of JSON-shaped values as a dict of plain JSON values."""
    if m is None:
        return None
    return {str(k): plain(v) for k, v in m.items()}


class Kubernetes:
    """A Kubernetes cluster, through its API.

        k8s = ktest_api.Kubernetes("~/.kube/config")
        k8s.pods("kube-system")

    kubeconfig: the kubeconfig file. Default: $KUBECONFIG, then ~/.kube/config.
    context: the context of the kubeconfig to use. Default: its current-context.

    Raises KtestError if there is no kubeconfig, or if it is not valid."""

    def __init__(self, kubeconfig: str | None = None, *, context: str | None = None) -> None:
        path = kubeconfig or os.environ.get("KUBECONFIG") or "~/.kube/config"
        if not os.path.exists(os.path.expanduser(path)):
            raise KtestError(f"no kubeconfig at {path}: give kubeconfig or set KUBECONFIG")
        self.api = KubeClient(_path(path), context or "")
        self.host: str = self.api.host  # the URL of the API server
        self.ctx = background()
        self.nodes: "Nodes | None" = None  # Nodes(kubernetes=self) sets it: then pod.run works

    def version(self) -> str:
        """The version of the API server, for example "v1.31.2".

        Raises KtestError if the API does not answer."""
        return self.api.server_version(self.ctx.with_timeout(30))

    def discover(self) -> builtins.list[inv.Discovered]:
        """The nodes of the cluster, with their addresses (for Nodes(kubernetes=...)).

        Raises KtestError if the API does not answer."""
        return self.api.discover_nodes(self.ctx.with_timeout(60))

    def apply(self, manifest: str | Mapping[str, JSONInput] | Sequence[Mapping[str, JSONInput]]) -> Handle:
        """Server-side apply YAML or JSON text, a dict, or a list of dicts, as it is. handle.undo()
        restores each object: it applies the old object again, or deletes an object that did not
        exist before (newest first)."""
        if isinstance(manifest, Mapping):
            text = json.dumps(plain(manifest))
        elif isinstance(manifest, str):
            text = manifest
        else:
            text = "\n---\n".join(json.dumps(plain(m)) for m in manifest)
        objs = decode(text)
        changes: builtins.list[tuple[Ref, JSON | None]] = []
        for obj in objs:
            ref = self.api.ref_of(self.ctx, obj)
            old = self.api.get(self.ctx, ref)
            self.api.apply(self.ctx, obj)
            changes.append((ref, old))
        return Handle(lambda: self._restore(changes))

    def _restore(self, changes: builtins.list[tuple[Ref, JSON | None]]) -> None:
        """Restore the objects of one apply, the last one first: apply the old object again, or delete
        an object that did not exist (and wait until it is gone)."""
        for ref, old in reversed(changes):
            if old is None:
                self.api.delete(self.ctx, ref, RESTORE_DELETE_WAIT, log.info)
            else:
                self.api.apply(self.ctx, applyable(old))

    def get(self, api_version: str, kind: str, name: str, namespace: str | None = None) -> Json | None:
        """The object, or None if it does not exist.

        Raises InvalidValue for an apiVersion, a kind, a name or a namespace of a wrong form."""
        _values.object_ref(api_version, kind, name, namespace)
        found = self.api.get(self.ctx, Ref(api_version, kind, name, namespace or ""))
        return Json(found) if found is not None else None

    def logs(
        self, namespace: str, pod: str, container: str | None = None, tail: int | None = None, previous: bool = False
    ) -> str | None:
        """The log of a container of a pod, from the API: the stdout and the stderr in order. container
        is needed for a pod with more than one container. tail gives only the last lines. previous=True
        gives the log of the last container that ended, for example before a restart. None if the pod
        does not exist.

        Raises InvalidValue for a namespace, a pod or a container name of a wrong form. Raises KtestError
        if the API refuses, for example when there is no earlier container."""
        _values.object_ref("v1", "Pod", pod, namespace)
        if container is not None:
            _values.container(container)
        query = {"container": container or "", "tailLines": str(tail) if tail is not None else ""}
        if previous:
            query["previous"] = "true"
        ns, name = urllib.parse.quote(namespace, safe=""), urllib.parse.quote(pod, safe="")
        path = f"/api/v1/namespaces/{ns}/pods/{name}/log"
        try:
            data = self.api.request_bytes(self.ctx, "GET", path, {k: v for k, v in query.items() if v})
        except StatusError as e:
            if is_not_found(e) and self.get("v1", "Pod", pod, namespace) is None:
                return None
            raise
        return data.decode(errors="replace")

    def list(
        self,
        api_version: str,
        kind: str,
        namespace: str | None = None,
        all_namespaces: bool = False,
        label_selector: str | None = None,
        field_selector: str | None = None,
    ) -> builtins.list[Json]:
        """The objects of a kind, in one namespace or in all namespaces.

        Raises InvalidValue for an apiVersion, a kind or a namespace of a wrong form."""
        _values.object_ref(api_version, kind, None, namespace)
        opts = ListOptions(
            api_version, kind, namespace or "", all_namespaces, label_selector or "", field_selector or ""
        )
        return [Json(get_dict(i)) for i in self.api.list(self.ctx, opts)]

    def pods(
        self,
        namespace: str | None = None,
        selector: str | None = None,
        node: "Node | str | None" = None,
        name: str | None = None,
    ) -> builtins.list[Pod]:
        """The pods by namespace (None: all namespaces), label selector, node, and name regexp."""
        fields = None
        if node:
            fields = f"spec.nodeName={_name(node)}"
        items = self.list(
            "v1",
            "Pod",
            namespace=namespace,
            all_namespaces=namespace is None,
            label_selector=selector,
            field_selector=fields,
        )
        pods = [Pod.from_raw(i, self.nodes) for i in items]
        if name:
            pattern = re.compile(name)
            pods = [p for p in pods if pattern.search(p.name)]
        return pods

    def running_pods(
        self,
        namespace: str | None = None,
        selector: str | None = None,
        node: "Node | str | None" = None,
        name: str | None = None,
    ) -> builtins.list[Pod]:
        """The pods() that run: the phase is Running, each container is ready, and the pod is not being
        deleted."""
        return [p for p in self.pods(namespace, selector, node, name) if p.running]

    def namespace(self, name: str, labels: Mapping[str, str] | None = None) -> Handle:
        """Create the namespace `name` (apply). handle.undo() deletes the namespace and all objects in
        it, if this call made it."""
        metadata: dict[str, JSONInput] = {"name": name}
        if labels:
            metadata["labels"] = dict(labels)
        return self.apply({"apiVersion": "v1", "kind": "Namespace", "metadata": metadata})

    def label(
        self, api_version: str, kind: str, name: str, labels: Mapping[str, str | None], namespace: str | None = None
    ) -> Handle:
        """Set labels on an object. None removes a label. handle.undo() sets the old values again. For
        example: api.k8s.label("v1", "Node", "beelink", {"lab/flannel": None})."""
        return self.patch(api_version, kind, name, {"metadata": {"labels": dict(labels)}}, namespace=namespace)

    def annotate(
        self,
        api_version: str,
        kind: str,
        name: str,
        annotations: Mapping[str, str | None],
        namespace: str | None = None,
    ) -> Handle:
        """Set annotations on an object, as label() sets labels."""
        return self.patch(
            api_version, kind, name, {"metadata": {"annotations": dict(annotations)}}, namespace=namespace
        )

    def patch(
        self,
        api_version: str,
        kind: str,
        name: str,
        patch: JSONInput,
        namespace: str | None = None,
        type: str = "merge",
    ) -> Handle:
        """Patch an object (type "merge", "strategic" or "json"). For a merge or a strategic patch,
        handle.undo() sets the old values of the changed keys again, with a merge patch.

        Raises InvalidValue for a reference or a type of a wrong form. Raises KtestError from
        handle.undo() for a json patch: it has no undo."""
        _values.object_ref(api_version, kind, name, namespace)
        _values.one_of(type, ("merge", "strategic", "json"), "patch type")
        body = plain(patch)
        ref = Ref(api_version, kind, name, namespace or "")
        old = self.api.get(self.ctx, ref)
        self.api.patch(self.ctx, ref, type, body)
        return Handle(lambda: self._unpatch(ref, type, old or {}, body))

    def _unpatch(self, ref: Ref, type: str, old: JSONValue, body: JSONValue) -> None:
        """Set the old values of the keys that a patch changed, with a merge patch."""
        if type == "json":
            raise KtestError(f"{ref.kind} {ref.name}: a json patch has no undo")
        self.api.patch(self.ctx, ref, "merge", inverse_merge(old, body))

    def delete(self, api_version: str, kind: str, name: str, namespace: str | None = None, wait: Duration = 0) -> None:
        """Delete the object. With wait, wait until it is gone.

        Raises InvalidValue for an apiVersion, a kind, a name or a namespace of a wrong form."""
        _values.object_ref(api_version, kind, name, namespace)
        self.api.delete(self.ctx, Ref(api_version, kind, name, namespace or ""), seconds(wait))

    def scale(self, kind: ScaleKind, name: str, namespace: str, replicas: int) -> Handle:
        """Set the replicas of a Deployment, StatefulSet or ReplicaSet. handle.undo() sets the old
        count again.

        Raises InvalidValue for another kind or a negative count."""
        _values.one_of(kind, get_args(ScaleKind), "kind that scale() changes")
        if replicas < 0:
            raise InvalidValue(f"replicas {replicas}: give 0 or more")
        return self.patch("apps/v1", kind, name, {"spec": {"replicas": replicas}}, namespace=namespace)

    def rollout_restart(self, kind: RestartKind, name: str, namespace: str) -> None:
        """Do what `kubectl rollout restart` does: put a time stamp on the pod template. Then the
        controller replaces each pod. A restart has no undo.

        Raises InvalidValue for another kind."""
        _values.one_of(kind, get_args(RestartKind), "kind that rollout_restart() restarts")
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        patch = {"spec": {"template": {"metadata": {"annotations": {"kubectl.kubernetes.io/restartedAt": stamp}}}}}
        self.patch("apps/v1", kind, name, patch, namespace=namespace, type="strategic")

    def boot_id(self, node: "Node | str") -> str:
        """The boot ID that the API reports for the node (status.nodeInfo.bootID)."""
        obj = self.get("v1", "Node", _name(node)) or Json()
        return obj.str("status", "nodeInfo", "bootID", default="")


class Ansible:
    """Ansible plays on the hosts of an inventory, with ansible-playbook. Each output line goes to the log
    ("ansible| ...").

    inventory: the Ansible inventory file.
    project_dir: the directory of the plays. A relative play path is relative to it. Default: the
        directory of the inventory."""

    def __init__(self, inventory: str, *, project_dir: str | None = None) -> None:
        path = _path(inventory)
        self._runner = Runner(path, _path(project_dir) if project_dir else os.path.dirname(path))
        self._ctx = background()

    def play(
        self,
        play: str,
        limit: "Node | str | None" = None,
        vars: Mapping[str, JSONInput] | None = None,
        env: dict[str, str] | None = None,
    ) -> None:
        """Run an Ansible play. A relative path is relative to project_dir. A play has no undo: to
        undo a play, run a play that undoes it.

        Raises AnsibleError if ansible-playbook is not found, if the play does not exist, or if it fails."""
        self._runner.available()
        path = self._runner.resolve(play)
        if not os.path.exists(path):
            raise AnsibleError(f"play {play}: {path} does not exist")
        self._runner.play(self._ctx, play, _optional_name(limit) or "", _plain_map(vars), dict(env) if env else None)


class Wait:
    """Waits on a cluster, and waits on a condition (until). Each long wait writes a "still waiting"
    line to the log each minute."""

    def __init__(self, kubernetes: Kubernetes) -> None:
        self._k8s = kubernetes

    @staticmethod
    def _finish(what: str, result: WaitResult, on_timeout: OnTimeout) -> WaitResult:
        if not result.ok and on_timeout == "raise":
            raise WaitTimeout(what, result)
        return result

    def node_ready(
        self, node: "Node | str", boot_id: str | None = None, timeout: Duration = "10m", on_timeout: OnTimeout = "raise"
    ) -> WaitResult:
        """Wait until the node is Ready in the API, and reports boot_id if it is given.

        Raises WaitTimeout after `timeout`. With on_timeout="return", returns a false WaitResult."""
        name, limit = _name(node), seconds(timeout)
        start = reported = time.monotonic()
        while True:
            status = "the API does not answer"
            try:
                st = self._k8s.api.node_status(self._k8s.ctx.with_timeout(30), name)
            except KubeError as e:
                last: JSONValue = str(e)
            else:
                last = st.to_json()
                if st.ready and (not boot_id or st.boot_id == boot_id):
                    result = WaitResult(True, time.monotonic() - start, last)
                    break
                status = "Ready, old boot" if st.ready else "not Ready"
            if time.monotonic() - reported >= PROGRESS_EVERY:
                reported = time.monotonic()
                log.info(progress_line(f"{name} Ready", reported - start, limit, status))
            if time.monotonic() - start > limit:
                result = WaitResult(False, time.monotonic() - start, last)
                break
            time.sleep(2)
        return self._finish(f"{_name(node)} Ready", result, on_timeout)

    def pods_settled(
        self,
        node: "Node | str",
        namespace: str | None = None,
        timeout: Duration = "10m",
        interval: Duration = "5s",
        on_timeout: OnTimeout = "raise",
    ) -> WaitResult:
        """Wait until each pod on the node is Running and Ready, or finished, and no pod is Terminating.

        Raises WaitTimeout after `timeout`. With on_timeout="return", returns a false WaitResult."""
        name, limit = _name(node), seconds(timeout)
        start = reported = time.monotonic()
        while True:
            state: dict[str, Any] = {}
            try:
                states = self._k8s.api.pods_on_node(self._k8s.ctx.with_timeout(60), name, namespace or "")
            except KubeError as e:
                state["error"] = str(e)
            else:
                unsettled = [p for p in states if not p.settled]
                counts = count_states(states)
                state.update(
                    counts=counts,
                    summary=format_counts(counts),
                    unsettled=[p.to_json() for p in unsettled[:20]],
                    pods=len(states),
                )
                if not unsettled:
                    result = WaitResult(True, time.monotonic() - start, state)
                    break
            if time.monotonic() - reported >= PROGRESS_EVERY:
                reported = time.monotonic()
                status = state.get("summary") or state.get("error")
                log.info(progress_line(f"pods settled on {name}", reported - start, limit, status))
            if time.monotonic() - start > limit:
                result = WaitResult(False, time.monotonic() - start, state)
                break
            time.sleep(seconds(interval))
        return self._finish(f"pods settled on {_name(node)}", result, on_timeout)

    def new_boot(
        self,
        node: "Node | str",
        old_boot_id: str,
        timeout: Duration = "30m",
        interval: Duration = 1,
        stopping: threading.Event | None = None,
    ) -> bool:
        """Wait until the API reports a boot ID other than old_boot_id for the node. Returns False if
        `stopping` is set first.

        Raises WaitTimeout after `timeout`."""
        return (
            self.until(
                lambda: self._boot_changed(node, old_boot_id),
                timeout=timeout,
                interval=interval,
                what=f"{_name(node)} new boot in the API",
                stopping=stopping,
                on_timeout="raise",
            )
            is not None
        )

    def _boot_changed(self, node: "Node | str", old_boot_id: str) -> bool:
        """True if the API reports a boot ID other than old_boot_id."""
        try:
            current = self._k8s.boot_id(node)
        except (KtestError, JSONError):
            return False  # the API can be unreachable while the node reboots
        return bool(current) and current != old_boot_id

    @overload
    def until(
        self,
        fn: Callable[[], T | None | Literal[False]],
        timeout: Duration = 600,
        interval: Duration = 5,
        what: str = "condition",
        on_timeout: Literal["raise"] = "raise",
        stopping: None = None,
        status: Callable[[], object] | None = None,
        report_every: Duration = PROGRESS_EVERY,
    ) -> T: ...

    @overload
    def until(
        self,
        fn: Callable[[], T | None | Literal[False]],
        timeout: Duration = 600,
        interval: Duration = 5,
        what: str = "condition",
        on_timeout: OnTimeout = "raise",
        stopping: threading.Event | None = None,
        status: Callable[[], object] | None = None,
        report_every: Duration = PROGRESS_EVERY,
    ) -> T | None: ...

    def until(
        self,
        fn: Callable[[], T | None | Literal[False]],
        timeout: Duration = 600,
        interval: Duration = 5,
        what: str = "condition",
        on_timeout: OnTimeout = "raise",
        stopping: threading.Event | None = None,
        status: Callable[[], object] | None = None,
        report_every: Duration = PROGRESS_EVERY,
    ) -> T | None:
        """Call fn() each `interval` until it returns a true value, and return that value. If
        `stopping` is set first, return None. Each `report_every` seconds (default 60), the log shows
        that the wait continues, with status() if it is given (for example "40 of 99 pods run"). The
        wait checks this after each call of fn(), so the lines come at most once in each `interval`.
        A wait with `stopping` runs in a background task and does not write these lines.

        Raises WaitTimeout after `timeout`. With on_timeout="return", returns None."""
        started = time.monotonic()
        reported = started
        stop = stopping or threading.Event()
        while not stop.is_set():
            value = fn()
            if value:
                return value
            elapsed = time.monotonic() - started
            if stopping is None and time.monotonic() - reported >= seconds(report_every):
                reported = time.monotonic()
                log.info(progress_line(what, elapsed, seconds(timeout), status() if status else None))
            if elapsed > seconds(timeout):
                if on_timeout == "raise":
                    raise WaitTimeout(what, WaitResult(ok=False, elapsed=elapsed, state=None))
                return None
            stop.wait(seconds(interval))
        return None
