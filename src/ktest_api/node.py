"""The nodes of an Ansible inventory, over SSH: commands, files, journals, units and reboots."""

from __future__ import annotations

import atexit
import base64
import builtins
import concurrent.futures
import copy
import hashlib
import io
import logging
import os
import re
import shlex
import shutil
import tarfile
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from types import TracebackType
from typing import TYPE_CHECKING, Any, override, TypeVar

from .cri import Cri
from .errors import CommandFailed, Error, InvalidValue, JSONError
from .device import ALL_DEVICES, Device, parse_devices
from . import _inventory as inv
from .ansible import Ansible
from ._proc import background, timestamp
from ._ssh import Client as SSHClient
from ._json import dig
from .deb import Dpkg
from .journal import NodeJournal
from .net import NetNS
from .systemd import Systemd
from .result import Boot, Handle, Result
from ._util import Duration, abs_path, name_of, seconds, utc_seconds

if TYPE_CHECKING:
    from .kubernetes import Kubernetes, NodeStatus, Pod
    from .wait import Wait

log = logging.getLogger("ktest_api")
T = TypeVar("T")


def _replace_paths(path: str) -> tuple[str, str]:
    """The quoted paths of the new file and of the original that replace_file uses for `path`."""
    d, base = os.path.split(path)
    return shlex.quote(os.path.join(d, f".{base}.ktest-new")), shlex.quote(os.path.join(d, f".{base}.ktest-orig"))


def _is_local(path: str) -> bool:
    """True if the path is relative and stays inside its directory."""
    if path == "" or os.path.isabs(path) or "\x00" in path:
        return False
    clean = os.path.normpath(path)
    return clean != ".." and not clean.startswith("../")


@dataclass(frozen=True)
class Process:
    pid: int
    ppid: int
    age: float  # the seconds since the process started
    comm: str
    state: str = ""  # as the STAT column of ps: R running, S sleeping, D uninterruptible, Z zombie, ...
    args: str = ""  # the command line
    raw: dict[str, str] = field(default_factory=dict, compare=False, repr=False)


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
    raw: dict[str, str] = field(default_factory=dict, compare=False, repr=False)


@dataclass(frozen=True)
class Certificate:
    path: str
    subject: str
    issuer: str
    not_after: float  # the Unix time in seconds when the certificate ends
    raw: dict[str, str] = field(default_factory=dict, compare=False, repr=False)


DF_FIELDS = "source,fstype,size,used,avail,itotal,iused,target"


def parse_df(text: str) -> "list[Filesystem]":
    """The filesystems in the output of `df -B1 --output=<DF_FIELDS>`. The mount point is the last field."""
    found = []
    for line in text.splitlines()[1:]:
        source, kind, size, used, avail, inodes, iused, mount = line.split(None, 7)
        num = [0 if v == "-" else int(v) for v in (size, used, avail, inodes, iused)]
        raw: dict[str, str] = dict(zip(DF_FIELDS.split(","), (source, kind, size, used, avail, inodes, iused, mount)))
        found.append(Filesystem(source, kind, *num, mount, raw=raw))
    return found


def parse_x509(path: str, text: str) -> Certificate:
    """The certificate in the output of `openssl x509 -noout -subject -issuer -enddate`."""
    fields = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
    subject, issuer, not_after = fields.get("subject"), fields.get("issuer"), fields.get("notAfter")
    if subject is None or issuer is None or not_after is None:
        raise JSONError(f"{path}: openssl x509 gives no subject, issuer or notAfter")
    end = utc_seconds(" ".join(not_after.split()), "%b %d %H:%M:%S %Y GMT")
    return Certificate(path, subject.strip(), issuer.strip(), end, raw=fields)


# The default start of node.reboot(): systemctl reboot over SSH. The reboot starts two seconds later,
# so that the SSH session ends first.
SSH_REBOOT = "systemd-run --quiet --on-active=2 --timer-property=AccuracySec=1s systemctl reboot"


def _start_name(fn: Callable[[], object]) -> str:
    """The name of a reboot start in the log: the qualified name of the function."""
    return str(getattr(fn, "__qualname__", None) or repr(fn))


class InventoryHost:
    """The entry of a node in the Ansible inventory (node.inventory). ktest-api reads the inventory one
    time, when a caller first asks."""

    def __init__(self, node: Node, nodes: Nodes) -> None:
        self._node = node
        self._nodes = nodes

    @property
    def host(self) -> str | None:
        """The name of this node in the Ansible inventory. The inventory host is the one with the inventory
        name, the Kubernetes name or the address of the node, or with an ansible_host that is the name or
        the address.

        Returns:
            The inventory host name, or None if the inventory does not have the node.

        Raises:
            AnsibleError: ansible-inventory cannot read the inventory."""
        hosts = dig(self._nodes.inventory_data(), "hosts", default={})
        for key in (self._node.inventory_name, self._node.name, self._node.address):
            if key in hosts:
                return key
        for key in hosts:
            if dig(hosts, key, "hostvars", "ansible_host") in (self._node.name, self._node.address):
                return str(key)
        return None

    @property
    def groups(self) -> list[str]:
        """The inventory groups of this node, also through child groups. The list does not contain "all".

        Returns:
            The group names. The list is empty if the node is not in the inventory.

        Raises:
            AnsibleError: ansible-inventory cannot read the inventory."""
        host = self.host
        return [str(g) for g in dig(self._nodes.inventory_data(), "hosts", host, "groups", default=[])] if host else []

    @property
    def hostvars(self) -> dict[str, Any]:
        """The variables of the node, as a play sees hostvars[node]. The variables of the node replace those
        of its groups and of "all".

        Returns:
            A copy of the variables. It is empty if the node is not in the inventory. Each node of
            Nodes comes from the inventory, so this does not occur in normal use.

        Raises:
            AnsibleError: ansible-inventory cannot read the inventory."""
        host = self.host
        if host is None:
            return {}
        return copy.deepcopy(dig(self._nodes.inventory_data(), "hosts", host, "hostvars", default={}))


class Node:
    """A node of the site: a host of the inventory, over SSH. node.netns is its host network namespace,
    and node.cri its container runtime."""

    def __init__(self, spec: inv.Node, nodes: "Nodes", ssh: SSHClient) -> None:
        self.name: str = spec.name  # the Kubernetes name, if the node is in the cluster
        self.address: str = spec.address
        self.inventory_name: str = spec.inventory_name or spec.name  # the name in the inventory, for example an IP
        self.user: str | None = spec.user or None
        self.in_cluster: bool = spec.in_cluster
        self.cri = Cri(self)  # the container runtime of the node, through crictl (ktest_api.cri)
        self.netns = NetNS(self)  # the host network namespace of the node (ktest_api.net)
        self.journal = NodeJournal(self)  # the systemd journal of the node (ktest_api.journal)
        self.systemd = Systemd(self)  # systemd on the node (ktest_api.systemd)
        self.dpkg = Dpkg(self)  # the dpkg database of the node (ktest_api.deb)
        self.inventory = InventoryHost(self, nodes)  # the entry of the node in the Ansible inventory
        self._spec = spec
        self._nodes = nodes
        self._ssh = ssh

    def _k8s(self) -> "Kubernetes":
        """The cluster of the node.

        Raises Error if the nodes have no cluster (Nodes without kubernetes=)."""
        k = self._nodes.kubernetes
        if k is None:
            raise Error(f"node {self.name}: no Kubernetes cluster: give Nodes(kubernetes=...), or use a Platform")
        return k

    @override
    def __repr__(self) -> str:
        return f"Node({self.name})"

    # The groups and the vars come from the Ansible inventory (Nodes(inventory=...)).
    # ktest-api reads the inventory one time, when a caller first asks.

    def devices(self) -> builtins.list[Device]:
        """The devices behind the interfaces of the node (from /sys/class/net/*/device), one entry for each
        device. Interfaces with no device (veth, bridge, vxlan, lo) add nothing.

        Returns:
            The devices. The list is empty if no interface has a device.

        Raises:
            CommandFailed: the shell command that reads /sys fails.
            Error: SSH does not reach the node, or the command does not end in time."""
        return parse_devices(self, self.run(["sh", "-c", ALL_DEVICES, "sh"]).stdout)

    def ofed_version(self) -> str | None:
        """The version of the installed Mellanox OFED (ofed_info -s), for example
        "MLNX_OFED_LINUX-5.8-1.1.2.1".

        Returns:
            The version, or None if OFED is not installed.

        Raises:
            CommandFailed: ofed_info is installed but fails.
            Error: SSH does not reach the node, or the command does not end in time."""
        res = self.run(["ofed_info", "-s"], check=False)
        if res.ok:
            return res.stdout.strip().rstrip(":")
        if res.rc == 127 or "not found" in res.stderr:
            return None
        raise CommandFailed(self.name, "ofed_info -s", res)

    def run(
        self,
        cmd: str | list[str],
        sudo: bool = False,
        timeout: Duration = 60,
        stdin: str | bytes | None = None,
        check: bool = True,
        cwd: str = "",
    ) -> Result:
        """Run a command on the node over SSH, as it is: as the SSH user, or under sudo with sudo=True. A str
        runs in sh. A list is an exact command with no shell, for example ["iptables-save", "-t", "nat"]:
        under sudo, a sudoers rule can allow exactly that command. With cwd, the command runs in that
        directory of the node. A relative cwd, and "~" or "~/...", is relative to the home directory of the
        SSH user (also with sudo=True). With check=False, the caller examines .rc.

        Returns:
            The Result: rc, stdout, stderr and the duration.

        Raises:
            InvalidValue: cmd is a list and cwd is given.
            CommandFailed: check=True and the exit code is not 0.
            Error: cwd is not a directory on the node. Also: SSH does not reach the node, or the command
                does not end in `timeout`."""
        if isinstance(cmd, list):
            if cwd:
                raise InvalidValue(f"{self.name}: an exact command (a list) has no cwd: it runs with no shell")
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
            raise Error(marker.removeprefix("ktest-api: "))
        if check and not res.ok:
            raise CommandFailed(self.name, cmd, res)
        return res

    def _exec(self, cmd: str | list[str], sudo: bool, timeout: Duration, stdin: str | bytes | None) -> Result:
        res = self._ssh.run(background().with_timeout(seconds(timeout)), self._spec, cmd, sudo, stdin or "")
        return Result(res.rc, res.stdout, res.stderr, res.duration)

    def boot_id(self) -> str:
        """The boot ID of the node, from /proc/sys/kernel/random/boot_id.

        Returns:
            The boot ID.

        Raises:
            Error: the node does not answer, or the boot ID cannot be read."""
        return self._ssh.boot_id(background().with_timeout(30), self._spec)

    def reachable(self, timeout: Duration = 30) -> bool:
        """Tells if the node answers over SSH now.

        Returns:
            True if `true` runs on the node. False while the node is down or reboots.

        Raises:
            Nothing."""
        try:
            return self.run("true", sudo=False, timeout=timeout, check=False).ok
        except Error:
            return False

    def reboot(self, via: Callable[[], object] | None = None, timeout: Duration = "15m") -> Boot:
        """Reboot the node in three steps:
        1. ktest-api reads the boot ID.
        2. via() starts the reboot. It returns when the reboot is started, and raises an exception if
           the reboot did not start. Default: systemctl reboot over SSH, under sudo.
        3. ktest-api waits for a new boot ID.
        It does not ask for a confirmation, and it does not check the other nodes. For example:
            node.reboot(via=lambda: osb.cold_boot(node))
            node.reboot(via=lambda: subprocess.run(["./bmc-cycle.sh", node.address], check=True))

        Returns:
            The Boot, when the node answers with a new boot ID.

        Raises:
            Error: the boot ID cannot be read before the reboot, or the node does not come back with a
                new boot ID in `timeout`.
            CommandFailed: the default start (systemctl reboot) fails.
            An exception of via() goes to the caller as it is."""
        name = _start_name(via) if via else "ssh"
        try:
            old = self.boot_id()
        except Error as e:
            raise Error(f"reading the boot ID of {self.name} before the reboot: {e}") from e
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
            except Error:
                if down is None:
                    down = timestamp()
                    log.info("%s is down", self.name)
            else:
                if new != old:
                    after = time.time() - requested
                    log.info("%s is back with boot_id %s, %.0fs after the request", self.name, new, after)
                    return Boot(self.name, old, new, issued, down, timestamp())
            if time.monotonic() > deadline:
                raise Error(
                    f"reboot of {self.name}: boot ID still {old} after {seconds(timeout):g}s"
                    f" (down seen: {'yes' if down else 'no'})"
                )
            time.sleep(3)

    def pull(self, remote: str, local: str, timeout: Duration = 300) -> None:
        """Copy the files in the node directory `remote` to the local directory `local` (tar over SSH, as
        root). Only regular files inside `remote` are copied.

        Raises:
            CommandFailed: tar fails on the node.
            Error: SSH does not reach the node, or the command does not end in time.
            OSError: a local file cannot be written."""
        res = self._ssh.run(
            background().with_timeout(seconds(timeout)), self._spec, ["tar", "-C", remote, "-cf", "-", "."], True
        )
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
        """Replace the file at `path` with `content`, as root. ktest-api writes the new file next to `path`
        and renames it to `path`. Thus a running program does not change ("Text file busy"), and no reader
        sees a partial file. The original file stays on the node as a hard link (.<name>.ktest-orig).
        handle.undo() and restore_file(path) move it back.

        Returns:
            A Handle. Its undo() calls restore_file(path).

        Raises:
            CommandFailed: a file is mounted over `path`, the original of an earlier replace_file is still
                there (call restore_file first), or a write, check or rename fails.
            Error: SSH does not reach the node, or the command does not end in time."""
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
        """Move the original of an earlier replace_file back to `path`, as root. If there is no original, do
        nothing. Thus a cleanup can call it in each case.

        Raises:
            CommandFailed: the move fails.
            Error: SSH does not reach the node, or the command does not end in time."""
        new, orig = _replace_paths(path)
        self.run(f"rm -f {new}\nif [ -e {orig} ]; then mv -f {orig} {shlex.quote(path)}; fi", sudo=True)

    def file(self, path: str, sudo: bool = True) -> str | None:
        """Read a file. It changes nothing. A sysctl is also a file:
        node.file("/proc/sys/net/ipv4/ip_forward"). It reads under sudo. With sudo=False, it reads as the
        SSH user.

        Returns:
            The content of the file, or None if the file does not exist.

        Raises:
            CommandFailed: the file exists but ktest-api cannot read it.
            Error: SSH does not reach the node, or the command does not end in time."""
        res = self.run(["cat", "--", path], check=False, sudo=sudo)
        if res.ok:
            return res.stdout
        if self.run(["test", "-e", path], check=False, sudo=sudo).rc == 1:
            return None
        raise CommandFailed(self.name, f"cat {path}", res)

    def has_file(self, path: str) -> bool:
        """Tells if the path exists on the node (a file, a directory or a different type). It runs under sudo.

        Returns:
            True if the path exists, False if not.

        Raises:
            CommandFailed: `test -e` itself fails (exit code 2 or more).
            Error: SSH does not reach the node, or the command does not end in time."""
        res = self.run(["test", "-e", path], check=False, sudo=True)
        if res.rc not in (0, 1):
            raise CommandFailed(self.name, f"test -e {path}", res)
        return res.ok

    def real_path(self, path: str, sudo: bool = True) -> str | None:
        """The absolute path with no symlinks, "." or "..". It runs the exact command
        `realpath -e -- <path>` under sudo. With sudo=False, it runs as the SSH user.

        Returns:
            The real path, or None if the path does not exist.

        Raises:
            CommandFailed: realpath fails for another reason, for example no access.
            Error: SSH does not reach the node, or the command does not end in time."""
        res = self.run(["realpath", "-e", "--", path], check=False, sudo=sudo)
        if res.ok:
            return res.stdout.strip()
        if "No such file" in res.stderr:
            return None
        raise CommandFailed(self.name, f"realpath -e -- {path}", res)

    def processes(self, comm: str) -> "builtins.list[Process]":
        """The processes whose command name (comm, at most 15 characters) matches the regexp `comm`. For
        example: node.processes(r"^(iptables|ip6tables|portmap)$").

        Returns:
            The matching processes. The list is empty if no process matches.

        Raises:
            re.error: `comm` is not a valid regexp.
            CommandFailed: ps fails.
            Error: SSH does not reach the node, or the command does not end in time."""
        pattern = re.compile(comm)
        found: builtins.list[Process] = []
        # comm has at most 15 characters, but it can contain spaces: ps pads it to 15.
        for line in self.run("ps -eo pid=,ppid=,etimes=,stat=,comm:15=,args=", sudo=False).lines():
            pid, ppid, age, state, rest = line.split(None, 4)
            name, cmdline = rest[:15].rstrip(), rest[15:].strip()
            if pattern.search(name):
                raw = {"pid": pid, "ppid": ppid, "etimes": age, "stat": state, "comm": name, "args": cmdline}
                found.append(Process(int(pid), int(ppid), float(age), name, state, cmdline, raw=raw))
        return found

    def filesystems(self) -> "builtins.list[Filesystem]":
        """The mounted filesystems of the node, with their size and inodes (GNU df). Needs no sudo.

        Returns:
            One Filesystem for each mount.

        Raises:
            CommandFailed: df fails, for example if a mount does not answer.
            Error: SSH does not reach the node, or the command does not end in time."""
        return parse_df(self.run(["df", "-B1", f"--output={DF_FIELDS}"], sudo=False).stdout)

    def certificate(self, path: str, sudo: bool = True) -> Certificate | None:
        """The X.509 certificate in the file at path (PEM). It runs the exact command
        `openssl x509 -noout -subject -issuer -enddate -in <path>`. It reads under sudo, as file(). With
        sudo=False, it reads as the SSH user.

        Returns:
            The Certificate, or None if the file does not exist.

        Raises:
            CommandFailed: openssl fails for another reason, for example no read access.
            Error: SSH does not reach the node, or the command does not end in time."""
        cmd = ["openssl", "x509", "-noout", "-subject", "-issuer", "-enddate", "-in", path]
        res = self.run(cmd, check=False, sudo=sudo)
        if not res.ok and "No such file" in res.stderr:
            return None
        if not res.ok:
            raise CommandFailed(self.name, shlex.join(cmd), res)
        return parse_x509(path, res.stdout)

    def pods(self) -> "builtins.list[Pod]":
        """The pods that the API schedules on this node, in all namespaces.

        Returns:
            The pods. The list is empty if no pod is on the node.

        Raises:
            Error: the nodes have no Kubernetes cluster (Nodes without kubernetes=).
            KubeError: the Kubernetes API refuses the call or does not answer."""
        return self._k8s().pods(node=self)

    def status(self) -> "NodeStatus | None":
        """The status of this node in the Kubernetes API: Ready, the conditions, capacity, allocatable,
        the boot ID and the kubelet version.

        Returns:
            The NodeStatus, or None if the node is not in the cluster.

        Raises:
            Error: the nodes have no Kubernetes cluster (Nodes without kubernetes=).
            KubeError: the Kubernetes API refuses the call or does not answer."""
        return self._k8s().node_status(self)

    def k8s_object(self) -> dict[str, Any] | None:
        """The Node object of the API for this node.

        Returns:
            The Node object, or None if the node is not in the cluster.

        Raises:
            Error: the nodes have no Kubernetes cluster (Nodes without kubernetes=).
            KubeError: the Kubernetes API refuses the call or does not answer."""
        return self._k8s().get("v1", "Node", self.name)

    def cordon(self) -> Handle:
        """Stop new pods on the node (spec.unschedulable).

        Returns:
            A Handle. Its undo() sets the old value again.

        Raises:
            Error: the nodes have no Kubernetes cluster (Nodes without kubernetes=).
            KubeError: the Kubernetes API refuses the call or does not answer."""
        return self._k8s().patch("v1", "Node", self.name, {"spec": {"unschedulable": True}})

    def uncordon(self) -> Handle:
        """Let new pods run on the node again. It does nothing if the node is not cordoned. Thus a cleanup
        can call it in each case.

        Returns:
            A Handle. Its undo() sets the old value again.

        Raises:
            Error: the nodes have no Kubernetes cluster (Nodes without kubernetes=).
            KubeError: the Kubernetes API refuses the call or does not answer."""
        return self._k8s().patch("v1", "Node", self.name, {"spec": {"unschedulable": False}})


class NodeGroup(builtins.list[Node]):
    """A list of nodes that can run a function on all of them at the same time."""

    def run(self, fn: Callable[[Node], T]) -> builtins.list[T]:
        """Call fn(node) on each node at the same time, in one thread for each node. Wait for all calls.

        Returns:
            The results of fn, in the order of the nodes.

        Raises:
            The first exception of fn, in the order of the nodes. Its notes tell the other nodes that
            failed."""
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
    """The hosts of an Ansible inventory, over SSH.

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
    share_connections: keep one local SSH master process for each node, and send all commands to the
        node through it. A command then needs no new SSH login. close() stops the processes. Python
        calls close() at exit. Default: False. Each command opens its own SSH connection, unless
        ~/.ssh/config sets ControlMaster.
    kubernetes: the cluster of the nodes. Then a node that is in the cluster has its Kubernetes name
        (it matches by name or address), the Kubernetes questions of a node work (node.pods(),
        node.cordon()), and the pods of kubernetes.pods() can run commands (pod.run). The inventory
        name stays in node.inventory_name.

    A node command runs as the SSH user. With sudo=True, it runs under sudo (not for the user root).

    Raises Error if the inventory does not exist, if ansible-inventory cannot read it, or if the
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
        share_connections: bool = False,
    ) -> None:
        path = abs_path(inventory)
        if not os.path.exists(path):
            raise Error(f"no inventory at {inventory}")
        self.kubernetes = kubernetes
        self._ssh = SSHClient(abs_path(ssh_key) if ssh_key else "", list(ssh_options))
        self._ansible = Ansible(path, project_dir=project_dir)
        self._inventory_data: dict[str, Any] | None = None
        self._group_vars: dict[str, dict[str, Any]] | None = None
        self._lock = threading.Lock()
        discovered = kubernetes.discover() if kubernetes is not None else None
        specs = inv.inventory_nodes(path, "")
        self._nodes = sorted(
            (Node(inv.node(spec, user or "", discovered), self, self._ssh) for spec in specs), key=lambda n: n.name
        )
        self._sockets = ""
        if share_connections:
            self._sockets = tempfile.mkdtemp(prefix="ktest-api-")
            self._ssh.multiplex(self._sockets)
            atexit.register(self.close)
        if kubernetes is not None:
            kubernetes.nodes = self

    def inventory_data(self) -> dict[str, Any]:
        """The hosts of the inventory with their groups and hostvars: {"hosts": {host: {"groups",
        "hostvars"}}}. ansible-inventory runs one time, at the first call.

        Returns:
            The inventory data.

        Raises:
            AnsibleError: ansible-inventory cannot read the inventory."""
        with self._lock:  # the nodes can ask from many threads at the same time
            if self._inventory_data is None:
                self._inventory_data = self._ansible.inventory()
            return self._inventory_data

    def close(self) -> None:
        """Stop the local SSH master processes of share_connections. It changes nothing on the nodes.
        Without share_connections, and at a second call, it does nothing.

        Raises:
            Nothing."""
        if not self._sockets:
            return
        try:
            self._ssh.close_masters([n._spec for n in self._nodes])  # pylint: disable=protected-access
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
        """Call fn(node) on each node at the same time (see NodeGroup.run).

        Returns:
            The results of fn, in the order of the nodes.

        Raises:
            The first exception of fn, in the order of the nodes (see NodeGroup.run)."""
        return NodeGroup(self._nodes).run(fn)

    def get(self, name: str) -> Node:
        """The node with this Kubernetes name, inventory name or address.

        Returns:
            The Node.

        Raises:
            KeyError: no node has the name or the address."""
        for n in self._nodes:
            if name in (n.name, n.inventory_name, n.address):
                return n
        raise KeyError(f"no node {name!r}; nodes: {[n.name for n in self._nodes]}")

    def others(self, node: "Node | str") -> NodeGroup:
        """All nodes, except this one.

        Returns:
            The other nodes, as a NodeGroup.

        Raises:
            Nothing."""
        return NodeGroup(n for n in self._nodes if n.name != name_of(node))

    def group_vars(self, name: str) -> dict[str, Any] | None:
        """The vars of the inventory group `name`, as group_vars/<name>.yml and the inventory set them. The
        vars of the hosts and of other groups are not merged in. "all" gives the vars for each host.
        Templates are not rendered. node.inventory.hostvars gives the merged vars of one node.

        Returns:
            A copy of the vars, or None if the inventory has no group with that name.

        Raises:
            AnsibleError: ansible-inventory cannot read the inventory."""
        with self._lock:
            if self._group_vars is None:
                self._group_vars = self._ansible.group_vars()
            found = self._group_vars
        return copy.deepcopy(found[name]) if name in found else None

    def group(self, name: str) -> NodeGroup:
        """The nodes in an inventory group, sorted by name. nodes.group("workers")[0] selects one node.

        Returns:
            The nodes, as a NodeGroup. It is empty if the group has no node or does not exist.

        Raises:
            AnsibleError: ansible-inventory cannot read the inventory."""
        return NodeGroup(sorted((n for n in self._nodes if name in n.inventory.groups), key=lambda n: n.name))
