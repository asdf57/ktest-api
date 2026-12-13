"""The objects of the platform: nodes, pods, the cluster (k8s), Ansible plays and waits. Each
method is one engine call or a few commands over SSH. The engine writes an undo to the journal for
each change. It runs the journal when the session closes."""

import abc
import base64
import builtins
import concurrent.futures
import contextlib
import copy
import dataclasses
import hashlib
import datetime
import json
import math
import os
import re
import shlex
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal, TypeAlias, TypeVar, overload, override

from ._json import JSON, Json, JSONError, JSONInput, JSONValue, get_dict, get_list, loads, plain
from ._current import KtestError, call, engine
from .net import Endpoint, pod_netns_command

if TYPE_CHECKING:

    from .engine.site import Node as SiteNode

T = TypeVar("T")

Duration: TypeAlias = str | int | float
OnTimeout: TypeAlias = Literal["raise", "return"]

_DURATION = re.compile(r"(\d+(?:\.\d+)?)(ms|h|m|s)")
_UNIT_SECONDS = {"h": 3600.0, "m": 60.0, "s": 1.0, "ms": 0.001}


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


def _optional_name(node: "Node | str | None") -> str | None:
    if not node:
        return None
    return _name(node)


class CommandFailed(KtestError):
    """A node command exits with a code other than 0, and check=True."""

    def __init__(self, node: str, cmd: str, result: "Result") -> None:
        super().__init__(f"{node}: `{cmd}` exited {result.rc}: {result.stderr.strip()[:500]}")
        self.result = result


class WaitTimeout(KtestError, TimeoutError):
    """A wait runs out of time. .result.state holds the last state that the wait saw."""

    def __init__(self, what: str, result: "WaitResult") -> None:
        super().__init__(
            f"{what} not reached after {result.elapsed:.0f}s; last state: {json.dumps(result.state)[:1000]}")
        self.result = result


PROGRESS_EVERY = 60.0  # seconds between the "still waiting" lines of a wait


def progress_line(what: str, elapsed: float, timeout: float, status: object = None) -> str:
    line = f"still waiting: {what} ({elapsed:.0f}s of {timeout:.0f}s)"
    return f"{line}: {status}" if status is not None else line


@dataclass(frozen=True)
class Process:
    pid: int
    ppid: int
    age: float  # the seconds since the process started
    comm: str


class Handle:
    """A change with an undo in the journal. undo() undoes the change now, not when the undo journal runs."""

    def __init__(self, undo_ids: list[int]) -> None:
        self.undo_ids: list[int] = [i for i in undo_ids if i]

    def undo(self) -> None:
        for undo_id in reversed(self.undo_ids):
            call(engine().undo_run, undo_id=undo_id)
        self.undo_ids = []

    def release(self) -> None:
        """Remove the undo from the journal and do not run it. Use it when the change is already undone."""
        for undo_id in self.undo_ids:
            call(engine().undo_release, undo_id=undo_id)
        self.undo_ids = []


@dataclass
class Result:
    rc: int
    stdout: str
    stderr: str
    duration: float
    handle: Handle = dataclasses.field(default_factory=lambda: Handle([]))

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


def journalctl_args(boot: int | None = 0,
                    units: list[str] | None = None,
                    kernel: bool = False,
                    grep: str | None = None,
                    since: "JournalTime | None" = None,
                    until: "JournalTime | None" = None,
                    priority: str | None = None,
                    identifiers: list[str] | None = None,
                    fields: dict[str, str] | None = None,
                    boot_wall: float | None = None) -> list[str]:
    """Returns the journalctl command for node.journal(). Seconds since the boot need boot_wall."""
    cmd: list[str] = [
        "journalctl", "-o", "json", "--no-pager", "--output-fields=MESSAGE,_SYSTEMD_UNIT,SYSLOG_IDENTIFIER"
    ]
    if boot is not None:
        cmd += ["-b", str(boot)]
    if kernel:
        cmd.append("-k")
    for u in units or []:
        cmd += ["-u", u]
    for i in identifiers or []:
        cmd += ["-t", i]
    if priority:
        cmd += ["-p", priority]
    if grep:
        cmd += ["--case-sensitive=true", "-g", grep]
    for flag, value, margin in (("--since", since, -CLOCK_MARGIN), ("--until", until, CLOCK_MARGIN)):
        if isinstance(value, str):
            cmd.append(f"{flag}={value}")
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
    activating: float | None
    main_started: float | None
    active: float | None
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
    raw: Json

    @classmethod
    def from_raw(cls, raw: Json) -> "Pod":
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
            raw=raw,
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

    @override
    def run(self,
            cmd: str,
            sudo: bool = True,
            timeout: Duration = 60,
            stdin: str | None = None,
            check: bool = True,
            undo: str | None = None) -> "Result":
        """Run a command in the network namespace of the pod, on its node. With undo=<cmd>, the undo
        journal runs <cmd> in the namespace.

        Raises CommandFailed if check=True and the exit code is not 0."""
        undo_cmd = pod_netns_command(self.uid, undo) if undo is not None else None
        res = call(engine().exec,
                   node=self.host,
                   cmd=pod_netns_command(self.uid, cmd),
                   sudo=sudo,
                   timeout=seconds(timeout),
                   stdin=stdin,
                   undo_cmd=undo_cmd)
        if check and not res.ok:
            raise CommandFailed(self.label, cmd, res)
        return res

    @property
    def running(self) -> bool:
        """True if the phase is Running, each container is ready, and the pod is not being deleted."""
        return self.phase == "Running" and self.ready and not self.deleting


def shell(cmd: str, timeout: Duration = 60, check: bool = True, env: dict[str, str] | None = None) -> Result:
    """Run sh -c cmd on this machine, in the directory of the session. The output is in the result
    (stdout, stderr), as for node.run. The log does not show it.

    Raises CommandFailed if check=True and the exit code is not 0."""
    res = call(engine().local_exec, cmd=cmd, timeout=seconds(timeout), env=dict(env) if env else None)
    if check and not res.ok:
        raise CommandFailed("local", cmd, res)
    return res


class RebootMethod(abc.ABC):
    """How node.reboot() starts a reboot. A reboot method is a subclass that implements start().
    ktest_api.reboot has the built-in methods."""

    @abc.abstractmethod
    def start(self, node: "Node") -> None:
        """Start the reboot of the node. Return when the reboot is started. Raise an exception if the
        reboot did not start."""

    @property
    def name(self) -> str:
        """The name in the log and the timeline."""
        return type(self).__name__


class Ssh(RebootMethod):
    """systemctl reboot over SSH. The reboot starts two seconds later, so that the SSH session ends first."""

    @override
    def start(self, node: "Node") -> None:
        node.run("systemd-run --quiet --on-active=2 --timer-property=AccuracySec=1s systemctl reboot", timeout=60)


class Hooks:
    """Code that an extension runs at platform events. Override the methods that you need. Add the
    object to platform.hooks. A hook runs in the thread of the event."""

    def before_reboot(self, node: "Node") -> None:
        """The guards of node.reboot() passed. The reboot method starts after the hooks."""

    def after_reboot(self, node: "Node", boot: "Boot | None") -> None:
        """The node is back with a new boot (boot), or the reboot method failed (boot is None)."""


class Node(Endpoint):
    """A node of the site. It is also a network endpoint: its host network namespace (see ktest_api.net)."""

    def __init__(self, spec: "SiteNode", inventory: Callable[[], Json], platform: "Platform") -> None:
        self.name: str = spec.name
        self.address: str = spec.address
        self.user: str | None = spec.user or None
        self.in_cluster: bool = spec.in_cluster
        self._inventory = inventory
        self._platform = platform

    @override
    def __repr__(self) -> str:
        return f"Node({self.name})"

    # The groups and the vars come from the Ansible inventory of the site (connect(inventory=...)),
    # by the node name. ktest-api reads the inventory one time, when a caller first asks.

    @property
    def groups(self) -> list[str]:
        """The inventory groups of this node, also through child groups. The list does not contain
        "all". The list is empty if the node is not in the inventory."""
        return self._inventory().obj("hosts", self.name).strs("groups")

    @property
    def hostvars(self) -> Json:
        """The variables of the node, as a play sees hostvars[node]. The variables of the node replace
        those of its groups and of "all".

        Raises KeyError if the node is not in the inventory."""
        hosts = self._inventory().obj("hosts")
        if self.name not in hosts:
            raise KeyError(f"node {self.name} is not in the Ansible inventory")
        return copy.deepcopy(hosts.obj(self.name, "hostvars"))

    @override
    @property
    def host(self) -> str:
        return self.name

    @override
    @property
    def label(self) -> str:
        return self.name

    @override
    def run(self,
            cmd: str,
            sudo: bool = True,
            timeout: Duration = 60,
            stdin: str | bytes | None = None,
            check: bool = True,
            undo: str | None = None) -> Result:
        """Run a command on the node over SSH. With check=False, the caller examines .rc. With
        undo=<cmd>, ktest-api writes <cmd> to the undo journal before the command runs.

        Raises CommandFailed if check=True and the exit code is not 0."""
        res = call(engine().exec,
                   node=self.name,
                   cmd=cmd,
                   sudo=sudo,
                   timeout=seconds(timeout),
                   stdin=stdin,
                   undo_cmd=undo)
        if check and not res.ok:
            raise CommandFailed(self.name, cmd, res)
        return res

    def boot_id(self) -> str:
        return call(engine().boot_id, node=self.name)

    def reachable(self, timeout: Duration = 30) -> bool:
        """True if the node answers over SSH now. False while the node is down or reboots."""
        try:
            return self.run("true", sudo=False, timeout=timeout, check=False).ok
        except KtestError:
            return False

    def reboot(self, via: RebootMethod | None = None, timeout: Duration = "15m") -> Boot:
        """Reboot the node in three steps:
        1. ktest-api checks the guards and reads the boot ID.
        2. The reboot method starts the reboot (default: Ssh, systemctl reboot over SSH).
        3. ktest-api waits for a new boot ID.
        Returns the Boot when the node answers with a new boot ID.
        Raises GuardRefused if another node is still disrupted or the reboot is not confirmed.
        Raises KtestError if the node does not come back with a new boot ID in `timeout`.
        The observations that run continue in the new boot, from before containerd and kubelet start."""
        method = via or Ssh()
        call(engine().reboot_begin, node=self.name, timeout=seconds(timeout), via=method.name)
        hooks = list(self._platform.hooks)
        for h in hooks:
            h.before_reboot(self)
        try:
            method.start(self)
        except BaseException as e:
            with contextlib.suppress(KtestError):  # the engine records the failed reboot. e is the cause.
                call(engine().reboot_end, node=self.name, error=f"{type(e).__name__}: {e}")
            for h in hooks:
                h.after_reboot(self, None)
            raise
        boot = call(engine().reboot_end, node=self.name)
        for h in hooks:
            h.after_reboot(self, boot)
        return boot

    def pull(self, remote: str, local: str, timeout: Duration = 300) -> None:
        """Copy the files in the node directory `remote` to the local directory `local` (tar over SSH)."""
        call(engine().pull, node=self.name, remote=remote, local=local, timeout=seconds(timeout))

    def replace_file(self, path: str, content: bytes, mode: str = "0644", undo: bool = True) -> Handle:
        """Replace the file at `path` with `content`. ktest-api writes the new file next to `path` and
        renames it to `path`. Thus a running program does not change ("Text file busy"), and no reader
        sees a partial file. With undo (the default), the original file stays as a hard link, and the
        undo renames it back. With undo=False, the change stays.

        Raises CommandFailed if undo=True and a file is mounted over `path`, or a copy from an earlier
        run is left."""
        q = shlex.quote(path)
        d, base = os.path.split(path)
        new = shlex.quote(os.path.join(d, f".{base}.ktest-new"))
        orig = shlex.quote(os.path.join(d, f".{base}.ktest-orig"))
        if undo:
            self.run(f"if grep -q ' {path} ' /proc/self/mountinfo; then echo 'a file is mounted over {path}' >&2;"
                     f" exit 3; fi\nif [ -e {orig} ]; then echo '{orig} exists: an earlier run did not restore"
                     f" {path}' >&2; exit 3; fi")
        sha = hashlib.sha256(content).hexdigest()
        upload = self.run(
            f"set -e\nbase64 -d > {new}\nchmod {mode} {new}\necho '{sha}  {new}' | sha256sum -c >/dev/null",
            stdin=base64.b64encode(content).decode(),
            timeout=300,
            undo=f"rm -f {new}" if undo else None)
        if not undo:
            self.run(f"mv -f {new} {q}")
            return Handle([])
        swap = self.run(f"set -e\nln {q} {orig}\nmv -f {new} {q}", undo=f"if [ -e {orig} ]; then mv -f {orig} {q}; fi")
        return Handle(upload.handle.undo_ids + swap.handle.undo_ids)

    def file(self, path: str) -> str | None:
        """The content of the file, or None if the file does not exist. It changes nothing. A sysctl
        is also a file: node.file("/proc/sys/net/ipv4/ip_forward").

        Raises CommandFailed if the file exists but ktest-api cannot read it."""
        res = self.run(
            f"cat -- {shlex.quote(path)} 2>/dev/null || {{ test -e {shlex.quote(path)} && exit 2; exit 3; }}",
            check=False)
        if res.rc == 3:
            return None
        if not res.ok:
            raise CommandFailed(self.name, f"cat {path}", res)
        return res.stdout

    def has_file(self, path: str) -> bool:
        """True if the path exists on the node (a file, a directory or a different type).

        Raises CommandFailed if `test -e` itself fails (exit code 2 or more)."""
        res = self.run(f"test -e {shlex.quote(path)}", check=False)
        if res.rc not in (0, 1):
            raise CommandFailed(self.name, f"test -e {path}", res)
        return res.ok

    def processes(self, comm: str) -> "builtins.list[Process]":
        """The processes whose command name (comm, at most 15 characters) matches the regexp `comm`.
        For example: node.processes(r"^(iptables|ip6tables|portmap)$")."""
        pattern = re.compile(comm)
        found: builtins.list[Process] = []
        for line in self.run("ps -eo pid=,ppid=,etimes=,comm=", sudo=False).lines():
            pid, ppid, age, name = line.split(None, 3)
            if pattern.search(name):
                found.append(Process(int(pid), int(ppid), float(age), name))
        return found

    def pods(self) -> "builtins.list[Pod]":
        """The pods that the API schedules on this node, in all namespaces."""
        return self._platform.k8s.pods(node=self)

    def k8s_object(self) -> Json | None:
        """The Node object of the API for this node, or None if the node is not in the cluster."""
        return self._platform.k8s.get("v1", "Node", self.name)

    def cordon(self) -> None:
        """Stop new pods on the node (spec.unschedulable). The undo uncordons the node."""
        self._platform.k8s.patch("v1",
                                 "Node",
                                 self.name, {"spec": {
                                     "unschedulable": True
                                 }},
                                 undo={"spec": {
                                     "unschedulable": False
                                 }})

    def uncordon(self) -> None:
        """Let new pods run on the node again. This change has no undo."""
        self._platform.k8s.patch("v1", "Node", self.name, {"spec": {"unschedulable": False}}, undo=False)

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
    ) -> Journal:
        """The journal entries of a boot (0: the current boot, -1: the previous boot, None: all boots).
        The times are in seconds since that boot.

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
            base = self._boot_wall(boot)
        cmd = journalctl_args(boot=boot,
                              units=units,
                              kernel=kernel,
                              grep=grep,
                              since=since,
                              until=until,
                              priority=priority,
                              identifiers=identifiers,
                              fields=fields,
                              boot_wall=base)
        res = self.run(shlex.join(cmd), timeout=300, check=False)
        if grep and res.rc != 0 and "pattern" in res.stderr.lower():  # a journalctl without PCRE2
            res = self.run(shlex.join([a for a in cmd if a not in ("-g", grep, "--case-sensitive=true")]),
                           timeout=300,
                           check=False)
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
                    JournalEntry(t=round(t, 3),
                                 unit=e.get("_SYSTEMD_UNIT", ""),
                                 message=msg,
                                 wall=wall,
                                 identifier=e.get("SYSLOG_IDENTIFIER", "")))
        return out

    def _boot_wall(self, boot: int) -> float:
        """Returns the wall time (Unix seconds) at the start of a boot, from one of its journal entries."""
        res = self.run(shlex.join(["journalctl", "-b",
                                   str(boot), "-n", "1", "-o", "json", "--output-fields=_BOOT_ID"]),
                       timeout=60)
        e = json.loads(res.stdout.splitlines()[-1])
        return (int(e["__REALTIME_TIMESTAMP"]) - int(e["__MONOTONIC_TIMESTAMP"])) / 1e6

    def boot_timeline(self,
                      units: list[str] | None = None,
                      files: list[str] | None = None,
                      processes: list[str] | None = None) -> BootTimeline:
        """The boot milestones: from systemd (the start of a unit, the active state, the failed
        units), the time when a file appeared (mtime), and the start of the oldest process for each name."""
        head = self.run(
            "cat /proc/sys/kernel/random/boot_id; cut -d' ' -f1 /proc/uptime; awk '/^btime/ {print $2}' /proc/stat; "
            "systemctl show -p UserspaceTimestampMonotonic -p FinishTimestampMonotonic",
            check=True,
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
        if units:
            props = ("Id,LoadState,ActiveState,SubState,Result,NRestarts,InactiveExitTimestampMonotonic,"
                     "ExecMainStartTimestampMonotonic,ActiveEnterTimestampMonotonic,InactiveEnterTimestampMonotonic")
            out = self.run(f"systemctl show -p {props} -- {shlex.join(units)}", check=True).stdout
            for block in out.split("\n\n"):
                p = _props(block)
                if not p.get("Id") or p.get("LoadState") == "not-found":
                    continue
                timeline.units[p["Id"]] = Unit(
                    name=p["Id"],
                    active_state=p.get("ActiveState", ""),
                    sub_state=p.get("SubState", ""),
                    result=p.get("Result", ""),
                    restarts=int(p.get("NRestarts") or 0),
                    activating=_usec(p.get("InactiveExitTimestampMonotonic")),
                    main_started=_usec(p.get("ExecMainStartTimestampMonotonic")),
                    active=_usec(p.get("ActiveEnterTimestampMonotonic")),
                    inactive=_usec(p.get("InactiveEnterTimestampMonotonic")),
                )
        failed = self.run("systemctl list-units --state=failed --plain --no-legend --no-pager", check=False).stdout
        timeline.failed = [line.split()[0] for line in failed.splitlines() if line.strip()]
        for f in files or []:
            res = self.run(f"stat -c %Y {shlex.quote(f)}", check=False)
            timeline.files[f] = None
            if res.ok:
                timeline.files[f] = float(int(res.stdout) - btime)
        for name in processes or []:
            res = self.run(f"pid=$(pgrep -xo {shlex.quote(name)}) && awk '{{print $22}}' /proc/$pid/stat", check=False)
            timeline.processes[name] = None
            if res.ok and res.stdout.strip():
                timeline.processes[name] = int(res.stdout) / 100  # from clock ticks (USER_HZ 100) to seconds
        return timeline


def _props(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            out[key] = value
    return out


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
            concurrent.futures.wait(futures)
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

    def __init__(self, platform: "Platform") -> None:
        self._platform = platform
        self._nodes: list[Node] | None = None
        self._inventory_data: Json | None = None
        self._inventory_lock = threading.Lock()

    def _load(self) -> list[Node]:
        if self._nodes is None:
            self._nodes = [Node(spec, self._inventory, self._platform) for spec in call(engine().node_list)]
        return self._nodes

    def _inventory(self) -> Json:
        with self._inventory_lock:  # the nodes can ask from many threads at the same time
            if self._inventory_data is None:
                self._inventory_data = Json(get_dict(call(engine().inventory)))
            return self._inventory_data

    def __iter__(self) -> Iterator[Node]:
        return iter(self._load())

    def __len__(self) -> int:
        return len(self._load())

    def __getitem__(self, index: int) -> Node:
        return self._load()[index]

    def run(self, fn: Callable[[Node], T]) -> builtins.list[T]:
        """Call fn(node) on each node at the same time (see NodeGroup.run)."""
        return NodeGroup(self._load()).run(fn)

    def get(self, name: str) -> Node:
        for n in self._load():
            if n.name == name:
                return n
        raise KeyError(f"no node {name!r}; nodes: {[n.name for n in self._load()]}")

    def others(self, node: "Node | str") -> NodeGroup:
        """All nodes of the site, except this one."""
        return NodeGroup(n for n in self._load() if n.name != _name(node))

    def group(self, name: str) -> NodeGroup:
        """The nodes in an inventory group, sorted by name. t.nodes.group("workers")[0] selects one
        node.

        Raises KtestError if the group has no node."""
        found = NodeGroup(sorted((n for n in self._load() if name in n.groups), key=lambda n: n.name))
        if not found:
            groups = sorted({g for n in self._load() for g in n.groups})
            raise KtestError(f"no node in the inventory group {name!r} (groups: {', '.join(groups) or 'none'})")
        return found


def _plain_map(m: Mapping[str, JSONInput] | None) -> JSON | None:
    """Returns a mapping of JSON-shaped values as a dict of plain JSON values."""
    if m is None:
        return None
    return {str(k): plain(v) for k, v in m.items()}


class K8s:

    def apply(self,
              manifest: str | Mapping[str, JSONInput] | Sequence[Mapping[str, JSONInput]],
              undo: bool = True) -> Handle:
        """Server-side apply YAML or JSON text, a dict, or a list of dicts. ktest-api sets the label
        ktest.io/run=<the label of the engine> on the objects. The undo deletes them. With undo=False,
        the objects stay. Use undo=False to change objects that this run did not create.

        Raises GuardRefused if undo=True and an object exists that this run did not create."""
        if isinstance(manifest, Mapping):
            text = json.dumps(plain(manifest))
        elif isinstance(manifest, str):
            text = manifest
        else:
            text = "\n---\n".join(json.dumps(plain(m)) for m in manifest)
        return Handle(call(engine().k8s_apply, manifest=text, with_undo=undo))

    def get(self, api_version: str, kind: str, name: str, namespace: str | None = None) -> Json | None:
        found = call(engine().k8s_get, api_version=api_version, kind=kind, name=name, namespace=namespace)
        return Json(found) if found is not None else None

    def list(
        self,
        api_version: str,
        kind: str,
        namespace: str | None = None,
        all_namespaces: bool = False,
        label_selector: str | None = None,
        field_selector: str | None = None,
    ) -> builtins.list[Json]:
        items = call(engine().k8s_list,
                     api_version=api_version,
                     kind=kind,
                     namespace=namespace,
                     all_namespaces=all_namespaces,
                     label_selector=label_selector,
                     field_selector=field_selector)
        return [Json(get_dict(i)) for i in items]

    def pods(self,
             namespace: str | None = None,
             selector: str | None = None,
             node: "Node | str | None" = None,
             name: str | None = None) -> builtins.list[Pod]:
        """The pods by namespace (None: all namespaces), label selector, node, and name regexp."""
        fields = None
        if node:
            fields = f"spec.nodeName={_name(node)}"
        items = self.list("v1",
                          "Pod",
                          namespace=namespace,
                          all_namespaces=namespace is None,
                          label_selector=selector,
                          field_selector=fields)
        pods = [Pod.from_raw(i) for i in items]
        if name:
            pattern = re.compile(name)
            pods = [p for p in pods if pattern.search(p.name)]
        return pods

    def running_pods(self,
                     namespace: str | None = None,
                     selector: str | None = None,
                     node: "Node | str | None" = None,
                     name: str | None = None) -> builtins.list[Pod]:
        """The pods() that run: the phase is Running, each container is ready, and the pod is not being
        deleted."""
        return [p for p in self.pods(namespace, selector, node, name) if p.running]

    def namespace(self, name: str, labels: Mapping[str, str] | None = None, undo: bool = True) -> str:
        """Create the namespace `name` and return the name. The undo deletes the namespace and all
        objects in it. With undo=False, the namespace stays."""
        metadata: dict[str, JSONInput] = {"name": name}
        if labels:
            metadata["labels"] = dict(labels)
        self.apply({"apiVersion": "v1", "kind": "Namespace", "metadata": metadata}, undo=undo)
        return name

    def label(self,
              api_version: str,
              kind: str,
              name: str,
              labels: Mapping[str, str | None],
              namespace: str | None = None,
              undo: bool = True) -> Handle:
        """Set labels on an object. None removes a label. The undo sets the old values again. With
        undo=False, the change stays. For example: t.k8s.label("v1", "Node", "beelink", {"lab/flannel": None}).

        Raises KtestError if undo=True and the object does not exist."""
        return self._metadata("labels", api_version, kind, name, labels, namespace, undo)

    def annotate(self,
                 api_version: str,
                 kind: str,
                 name: str,
                 annotations: Mapping[str, str | None],
                 namespace: str | None = None,
                 undo: bool = True) -> Handle:
        """Set annotations on an object, as label() sets labels."""
        return self._metadata("annotations", api_version, kind, name, annotations, namespace, undo)

    def _metadata(self, part: str, api_version: str, kind: str, name: str, values: Mapping[str, str | None],
                  namespace: str | None, undo: bool) -> Handle:
        patch: JSONInput = {"metadata": {part: dict(values)}}
        if not undo:
            return self.patch(api_version, kind, name, patch, undo=False, namespace=namespace)
        current = self.get(api_version, kind, name, namespace=namespace)
        if current is None:
            raise KtestError(f"{kind} {name} does not exist")
        old = current.obj("metadata", part) if current.has("metadata", part) else Json({})
        restore: JSONInput = {"metadata": {part: {k: old.str(k) if old.has(k) else None for k in values}}}
        return self.patch(api_version, kind, name, patch, undo=restore, namespace=namespace)

    def patch(self,
              api_version: str,
              kind: str,
              name: str,
              patch: JSONInput,
              *,
              undo: JSONInput | Literal[False],
              namespace: str | None = None,
              type: str = "merge") -> Handle:
        """Patch an object. `undo` is the patch (of the same type) that undoes the change. The undo
        journal applies it. With undo=False, the change stays. A patch has no automatic undo."""
        undo_patch = None if undo is False else undo
        undo_id = call(engine().k8s_patch,
                       api_version=api_version,
                       kind=kind,
                       name=name,
                       namespace=namespace,
                       type=type,
                       patch=plain(patch),
                       undo_patch=None if undo_patch is None else plain(undo_patch))
        return Handle([undo_id])

    def delete(self, api_version: str, kind: str, name: str, namespace: str | None = None, wait: Duration = 0) -> None:
        call(engine().k8s_delete,
             api_version=api_version,
             kind=kind,
             name=name,
             namespace=namespace,
             wait=seconds(wait))

    def scale(self, kind: str, name: str, namespace: str, replicas: int, undo: int | None = None) -> Handle:
        """Set the replicas of a Deployment, StatefulSet or ReplicaSet. `undo` is the count that the
        undo sets. With None, there is no undo, for example for objects that the undo deletes."""
        return self.patch("apps/v1",
                          kind,
                          name, {"spec": {
                              "replicas": replicas
                          }},
                          undo=False if undo is None else {"spec": {
                              "replicas": undo
                          }},
                          namespace=namespace)

    def rollout_restart(self, kind: str, name: str, namespace: str) -> None:
        """Do what `kubectl rollout restart` does: put a time stamp on the pod template. Then the
        controller replaces each pod. This change has no undo."""
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        patch = {"spec": {"template": {"metadata": {"annotations": {"kubectl.kubernetes.io/restartedAt": stamp}}}}}
        self.patch("apps/v1", kind, name, patch, undo=False, namespace=namespace, type="strategic")

    def boot_id(self, node: "Node | str") -> str:
        """The boot ID that the API reports for the node (status.nodeInfo.bootID)."""
        obj = self.get("v1", "Node", _name(node)) or Json()
        return obj.str("status", "nodeInfo", "bootID", default="")


class Ansible:

    def play(
        self,
        play: str,
        limit: "Node | str | None" = None,
        vars: Mapping[str, JSONInput] | None = None,
        undo_vars: Mapping[str, JSONInput] | None = None,
        undo_play: str | None = None,
        undo_limit: str | None = None,
        env: dict[str, str] | None = None,
    ) -> Handle:
        """Run an Ansible play. The path is relative to ansible.project_dir of the site. With undo_vars
        or undo_play, ktest-api writes the undo play to the journal before the play runs. For example:
        vars={"mode": "install"}, undo_vars={"mode": "uninstall"}."""
        undo_id = call(engine().play,
                       play=play,
                       limit=_optional_name(limit),
                       vars=_plain_map(vars),
                       undo_vars=_plain_map(undo_vars),
                       undo_play=undo_play,
                       undo_limit=undo_limit,
                       env=dict(env) if env else None)
        return Handle([undo_id])


class Wait:

    def __init__(self, platform: "Platform") -> None:
        self._t = platform

    @staticmethod
    def _finish(what: str, result: WaitResult, on_timeout: OnTimeout) -> WaitResult:
        if not result.ok and on_timeout == "raise":
            raise WaitTimeout(what, result)
        return result

    def node_ready(self,
                   node: "Node | str",
                   boot_id: str | None = None,
                   timeout: Duration = "10m",
                   on_timeout: OnTimeout = "raise") -> WaitResult:
        """Wait until the node is Ready in the API, and reports boot_id if it is given.

        Raises WaitTimeout after `timeout`. With on_timeout="return", returns a false WaitResult."""
        result = call(engine().wait_node_ready, node=_name(node), boot_id=boot_id, timeout=seconds(timeout))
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
        result = call(engine().wait_pods_settled,
                      node=_name(node),
                      namespace=namespace,
                      timeout=seconds(timeout),
                      interval=seconds(interval))
        return self._finish(f"pods settled on {_name(node)}", result, on_timeout)

    def new_boot(self,
                 node: "Node | str",
                 old_boot_id: str,
                 timeout: Duration = "30m",
                 interval: Duration = 1,
                 stopping: threading.Event | None = None) -> bool:
        """Wait until the API reports a boot ID other than old_boot_id for the node. Returns False if
        `stopping` is set first.

        Raises WaitTimeout after `timeout`."""

        def changed() -> bool:
            try:
                current = self._t.k8s.boot_id(node)
            except (KtestError, JSONError):
                return False  # the API can be unreachable while the node reboots
            return bool(current) and current != old_boot_id

        return self.until(changed,
                          timeout=timeout,
                          interval=interval,
                          what=f"{_name(node)} new boot in the API",
                          stopping=stopping,
                          on_timeout="raise") is not None

    @overload
    def until(self,
              fn: Callable[[], T | None | Literal[False]],
              timeout: Duration = 600,
              interval: Duration = 5,
              what: str = "condition",
              on_timeout: Literal["raise"] = "raise",
              stopping: None = None,
              status: Callable[[], object] | None = None) -> T:
        ...

    @overload
    def until(self,
              fn: Callable[[], T | None | Literal[False]],
              timeout: Duration = 600,
              interval: Duration = 5,
              what: str = "condition",
              on_timeout: OnTimeout = "raise",
              stopping: threading.Event | None = None,
              status: Callable[[], object] | None = None) -> T | None:
        ...

    def until(self,
              fn: Callable[[], T | None | Literal[False]],
              timeout: Duration = 600,
              interval: Duration = 5,
              what: str = "condition",
              on_timeout: OnTimeout = "raise",
              stopping: threading.Event | None = None,
              status: Callable[[], object] | None = None) -> T | None:
        """Call fn() each `interval` until it returns a true value, and return that value. If
        `stopping` is set first, return None. Each PROGRESS_EVERY seconds, the log shows that the wait
        continues, with status() if it is given (for example "40 of 99 pods run"). A wait with
        `stopping` runs in a background task and does not write these lines.

        Raises WaitTimeout after `timeout`. With on_timeout="return", returns None."""
        started = time.monotonic()
        reported = started
        stop = stopping or threading.Event()
        while not stop.is_set():
            value = fn()
            if value:
                return value
            elapsed = time.monotonic() - started
            if stopping is None and time.monotonic() - reported >= PROGRESS_EVERY:
                reported = time.monotonic()
                self._t.log(progress_line(what, elapsed, seconds(timeout), status() if status else None))
            if elapsed > seconds(timeout):
                if on_timeout == "raise":
                    raise WaitTimeout(what, WaitResult(ok=False, elapsed=elapsed, state=None))
                return None
            stop.wait(seconds(interval))
        return None


class Platform:
    """The nodes and the cluster of a site. In a ktest scenario, it is `t`. In a program, connect()
    opens one. Its objects send their calls to the engine of this process."""

    def __init__(self) -> None:
        self.nodes = Nodes(self)
        self.k8s = K8s()
        self.ansible = Ansible()
        self.wait = Wait(self)
        self.hooks: list[Hooks] = []  # the extensions add their Hooks here (see Hooks)

    def node(self, name: str) -> Node:
        return self.nodes.get(name)

    def log(self, message: object) -> None:
        """Write a line to the log of the engine."""
        call(engine().log, str(message))

    def shell(self, cmd: str, timeout: Duration = 60, check: bool = True, env: dict[str, str] | None = None) -> Result:
        """Run sh -c cmd on this machine (see shell)."""
        return shell(cmd, timeout=timeout, check=check, env=env)
