"""The nodes of an Ansible inventory, over SSH: commands, files, journals, units and reboots."""

from __future__ import annotations

import atexit
import builtins
import concurrent.futures
import copy
import dataclasses
import hashlib
import io
import logging
import os
import posixpath
import re
import shlex
import shutil
import tarfile
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from types import TracebackType
from typing import TYPE_CHECKING, Any, TypeVar, override

from . import _inventory as inv
from . import _values
from ._json import loads_dict
from ._node_parse import (
    CNI_DIR,
    CNI_EXTENSIONS,
    DF_COMMAND,
    DF_FIELDS,
    FACT_FILES,
    FACT_LINES,
    OS_RELEASE_FILES,
    TIMESYNC_SECONDS,
    TIMESYNC_STATUS,
    ZOMBIE_ARGS,
    Certificate,
    CniConfig,
    Facts,
    FileContent,
    Filesystem,
    KernelCmdline,
    Mount,
    Process,
    _facts,
    _mountinfo,
    display_width,
    parse_cmdline,
    parse_df,
    parse_x509,
)
from ._proc import Deadline, timestamp
from ._ssh import Client as SSHClient
from ._stderr import DF_MOUNT_ERROR, NO_KERNEL_MODULE, NO_TIMESYNCD, has_line, only, path_not_there, says
from ._util import Duration, abs_path, name_of, raw_data, seconds, setting
from .ansible import Ansible, InventoryEntry
from .cri import Cri
from .device import Device, read_devices
from .dpkg import Dpkg
from .errors import CommandFailed, Error, InvalidValue, JSONError, NotFound, Refused, Unreachable, WaitTimeout
from .journal import NodeJournal
from .kernel import CONNTRACK_FILES, Conntrack, KernelModule, grep_files, parse_conntrack, parse_modules
from .limits import Limits, PathField, at_most, refuse_write
from .net import NetNS
from .result import Boot, Handle, Result, WaitResult
from .systemd import Systemd

__all__ = [
    "CNI_DIR",
    "CNI_EXTENSIONS",
    "DF_COMMAND",
    "DF_FIELDS",
    "FACT_FILES",
    "FACT_LINES",
    "OS_RELEASE_FILES",
    "TIMESYNC_SECONDS",
    "TIMESYNC_STATUS",
    "ZOMBIE_ARGS",
    "Certificate",
    "CniConfig",
    "Facts",
    "FileContent",
    "Filesystem",
    "InventoryHost",
    "KernelCmdline",
    "Mount",
    "Node",
    "NodeGroup",
    "Nodes",
    "Process",
    "SharedConnectionConfig",
    "display_width",
    "parse_cmdline",
    "parse_df",
    "parse_x509",
]

if TYPE_CHECKING:
    from .kubernetes import K8sNode

log = logging.getLogger("ktest_api")
T = TypeVar("T")


def _replace_paths(path: str) -> tuple[str, str]:
    """Returns the paths of the new file and of the original that replace_file uses for `path`. Raises
    TypeError if the path is not a str, and InvalidValue if it is not an absolute file path."""
    d, base = os.path.split(_values.absolute_path(path, "the path"))
    if not base:
        raise InvalidValue(f"the path {path!r} is a directory: give a file path")
    return os.path.join(d, f".{base}.ktest-new"), os.path.join(d, f".{base}.ktest-orig")


def _is_local(path: str) -> bool:
    """Returns True if the path is relative and stays inside its directory, else False. Raises nothing."""
    if path == "" or os.path.isabs(path) or "\x00" in path:
        return False
    clean = os.path.normpath(path)
    return clean != ".." and not clean.startswith("../")


def _joined(lines: list[str] | None) -> str | None:
    """Returns the lines of a file as one text with a newline between them, or None for None. Raises nothing."""
    return "\n".join(lines) if lines is not None else None


def _write_member(tar: tarfile.TarFile, member: tarfile.TarInfo, local: str) -> None:
    """Write a regular file of the archive below `local`. Other members, and paths that leave `local`,
    are skipped. Raises OSError if the local file cannot be written, and tarfile.TarError if the archive
    is not correct: pull turns them into Error and JSONError."""
    name = os.path.normpath(member.name)
    f = tar.extractfile(member) if member.isreg() and _is_local(name) else None
    if f is None:
        return
    path = os.path.join(local, name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as out:
        out.write(f.read())


# The default start of node.reboot(): systemd-run starts `systemctl reboot` two seconds later, under sudo
# over SSH. Thus the SSH session ends first.
SSH_REBOOT = ["systemd-run", "--quiet", "--on-active=2", "--timer-property=AccuracySec=1s", "systemctl", "reboot"]


def _module_loaded(modules: "list[KernelModule]", name: str) -> bool:
    """Tell if the module of the name is in the list. /proc/modules writes "_" for "-", as the kernel keeps
    the name. Returns True if it is, else False. Raises nothing."""
    return name.replace("-", "_") in {m.name for m in modules}


def _start_name(fn: Callable[[], object]) -> str:
    """Returns the name of a reboot start in the log: the qualified name of the function, or its repr.
    Raises nothing."""
    return str(getattr(fn, "__qualname__", None) or repr(fn))


class InventoryHost:
    """The entry of a node in the Ansible inventory (node.inventory). ktest-api reads the inventory one
    time, when a caller first asks."""

    def __init__(self, node: Node, nodes: Nodes) -> None:
        """Keep the node and its Nodes. It reads nothing. Raises nothing."""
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
            AnsibleError: ansible-inventory cannot read the inventory.
            JSONError: the output of ansible-inventory has a wrong form.
            WaitTimeout: ansible-inventory does not end in 300 s."""
        hosts = self._nodes.inventory_data()
        for key in (self._node.inventory_name, self._node.name, self._node.address):
            if key in hosts:
                return key
        for h in hosts.values():
            if h.hostvars.get("ansible_host") in (self._node.name, self._node.address):
                return h.name
        return None

    @property
    def groups(self) -> list[str]:
        """The inventory groups of this node, also through child groups. As Ansible's group_names, the list
        does not contain "all": each host is in "all".

        Returns:
            The group names. The list is empty if the node is not in the inventory.

        Raises:
            AnsibleError: ansible-inventory cannot read the inventory.
            JSONError: the output of ansible-inventory has a wrong form.
            WaitTimeout: ansible-inventory does not end in 300 s."""
        host = self.host
        return list(self._nodes.inventory_data()[host].groups) if host else []

    @property
    def hostvars(self) -> dict[str, Any]:
        """The variables of the node, as a play sees hostvars[node]. The variables of the node replace those
        of its groups and of "all".

        Returns:
            A copy of the variables. It is empty if the node is not in the inventory. Each node of
            Nodes comes from the inventory, so this does not occur in normal use.

        Raises:
            AnsibleError: ansible-inventory cannot read the inventory.
            JSONError: the output of ansible-inventory has a wrong form.
            WaitTimeout: ansible-inventory does not end in 300 s."""
        host = self.host
        if host is None:
            return {}
        return copy.deepcopy(self._nodes.inventory_data()[host].hostvars)


class Node:
    """A node of the site: a host of the inventory, over SSH. node.netns is its host network namespace,
    and node.cri its container runtime."""

    def __init__(self, spec: inv.Node, nodes: "Nodes", ssh: SSHClient) -> None:
        """Make the node and its parts. It connects to nothing. Raises nothing."""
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
        self.limits: Limits = nodes.limits  # the limits of Nodes: the methods of the node enforce them
        self._spec = spec
        self._nodes = nodes
        self._ssh = ssh

    @override
    def __repr__(self) -> str:
        """Returns "Node(<name>)". Raises nothing."""
        return f"Node({self.name})"

    # The groups and the vars come from the Ansible inventory (Nodes(inventory=...)).
    # ktest-api reads the inventory one time, when a caller first asks.

    def devices(self, raw: bool = False) -> builtins.list[Device]:
        """The devices behind the interfaces of the node (from /sys/class/net/*/device), one entry for each
        device. Interfaces with no device (veth, bridge, vxlan, lo) add nothing.
        raw=True: .raw holds what the source sent. Else .raw is None.

        Returns:
            The devices. The list is empty if no interface has a device.

        Raises:
            CommandFailed: ls, find or grep fails (see read_devices).
            JSONError: a numa_node of a device is not a number.
            Unreachable: SSH does not reach the node.
            WaitTimeout: a command does not end in time.
            TypeError: raw is not a bool. Nothing runs."""
        _values.boolean(raw, "raw")
        names = self.run(["ls", "-1", "--", "/sys/class/net"]).lines()
        return read_devices(self, [f"/sys/class/net/{name}/device" for name in names], raw)

    def facts(self, raw: bool = False) -> Facts:
        """The basic facts of the node. Five exact commands run as the SSH user:
        `uname -n -r -m`, `grep -H` of /etc/os-release, /usr/lib/os-release, /proc/meminfo, /proc/stat and
        /proc/uptime (only the lines that it needs), `lscpu -J`, `timedatectl show` and
        `timeout -k 1 5 timedatectl timesync-status`. The OS comes from /etc/os-release, or from
        /usr/lib/os-release if /etc/os-release does not exist (os-release(5)).
        The node stops timesync-status after TIMESYNC_SECONDS (5).
        raw=True: .raw holds what the source sent. Else .raw is None.

        Returns:
            The Facts. clock_offset is None if timesync-status gives no offset:
            - systemd-timesyncd does not run (timesync-status fails with "timesync1" in its stderr),
            - timesync-status does not end in TIMESYNC_SECONDS (timeout exits 124, or 137 after the kill),
            - timesyncd has no offset yet.

        Raises:
            CommandFailed: a command fails, also timedatectl timesync-status for another cause. grep fails
                if a file of /proc or both os-release files do not exist.
            JSONError: the output of a command has a wrong form: no three words of uname, no NAME, MemTotal,
                btime or uptime, lscpu output that is not JSON or has no CPU count, no NTPSynchronized, or a
                clock offset that is not a number.
            Unreachable: SSH does not reach the node.
            WaitTimeout: a command does not end in time.
            TypeError: raw is not a bool. Nothing runs."""
        _values.boolean(raw, "raw")
        uname = self.run(["uname", "-n", "-r", "-m"]).stdout
        grep = ["grep", "-H", *FACT_LINES, "--", *FACT_FILES]
        found = self.run(grep, check=False)
        files, other = grep_files(found.stdout, found.stderr, list(FACT_FILES))
        missing = [path for path, lines in files.items() if lines is None]
        one_os_release = missing in ([OS_RELEASE_FILES[0]], [OS_RELEASE_FILES[1]])
        if other or not ((found.rc in (0, 1) and not missing) or (found.rc == 2 and one_os_release)):
            raise CommandFailed(self.name, shlex.join(grep), found)
        os_release = OS_RELEASE_FILES[1] if OS_RELEASE_FILES[0] in missing else OS_RELEASE_FILES[0]
        lscpu = self.run(["lscpu", "-J"]).json()
        clock = self.run(["timedatectl", "show"]).stdout
        timesync = self.run(TIMESYNC_STATUS, check=False)
        if not timesync.ok and timesync.rc not in (124, 137) and not says(timesync.rc, timesync.stderr, NO_TIMESYNCD):
            raise CommandFailed(self.name, shlex.join(TIMESYNC_STATUS), timesync)
        status = timesync.stdout if timesync.ok else None
        return _facts(self.name, uname, found.stdout, os_release, lscpu, clock, status, raw)

    def kernel_cmdline(self, raw: bool = False) -> KernelCmdline:
        """The parameters of the kernel command line of the running kernel, from the exact command
        `cat /proc/cmdline` as the SSH user.
        raw=True: .raw holds what the source sent. Else .raw is None.

        Returns:
            The KernelCmdline.

        Raises:
            CommandFailed: cat fails.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time.
            TypeError: raw is not a bool. Nothing runs."""
        _values.boolean(raw, "raw")
        return parse_cmdline(self.run(["cat", "/proc/cmdline"]).stdout, raw)

    def conntrack(self, raw: bool = False) -> Conntrack | None:
        """The connection tracking table of the host network namespace: the count of entries, the most entries,
        and the counters of the kernel (the sums over the CPUs). It reads nf_conntrack_count and
        nf_conntrack_max of /proc/sys/net/netfilter, and /proc/net/stat/nf_conntrack, with the exact command
        `grep -H ^ -- <the three files>` as the SSH user. Each user can read these files. It needs no conntrack
        tool.
        raw=True: .raw holds the lines of each file. Else .raw is None.

        The Limits of Nodes apply, as in sysctl(): with allowed_file_paths, each of the three files must match
        a pattern. The check uses the text of the path only.

        Returns:
            The Conntrack, or None if nf_conntrack_count does not exist: the module nf_conntrack is not
            loaded. A counter is None if the kernel does not count it.

        Raises:
            Refused: the limits refuse one of the files. Nothing runs.
            CommandFailed: grep fails for a cause other than a missing file, for example "Permission denied".
            JSONError: a value is not a number, or the stat file has a wrong form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time.
            TypeError: raw is not a bool. Nothing runs."""
        _values.boolean(raw, "raw")
        for path in CONNTRACK_FILES:
            why = self.limits.path_refusal(path, "allowed_file_paths")
            if why:
                raise Refused(f"{self.name}: conntrack ({path}): {why}")
        return parse_conntrack(self._grep_files(list(CONNTRACK_FILES)), raw)

    def kernel_modules(self, raw: bool = False) -> "builtins.list[KernelModule]":
        """The loaded kernel modules: the name, the size, the modules that use each one, and the state. It
        runs the exact command `cat /proc/modules` as the SSH user.
        raw=True: .raw holds the line of each module. Else .raw is None.

        Returns:
            The modules, in the order of /proc/modules. The list is empty if the kernel has no
            /proc/modules (a kernel without modules).

        Raises:
            CommandFailed: cat fails for a cause other than a missing file ("No such file" or "Not a
                directory").
            JSONError: a line has a wrong form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time.
            TypeError: raw is not a bool. Nothing runs."""
        _values.boolean(raw, "raw")
        res = self.run(["cat", "/proc/modules"], check=False)
        if not res.ok and path_not_there(res.rc, res.stderr):
            return []
        if not res.ok:
            raise CommandFailed(self.name, "cat /proc/modules", res)
        return parse_modules(res.stdout, raw)

    def sysctl(self, names: "builtins.list[str]") -> dict[str, str | None]:
        """The values of kernel parameters (sysctls) of the host network namespace, as `sysctl -n` shows them.
        A name is "net.ipv4.ip_forward", or "net/ipv4/conf/eth0.100/rp_filter" for an interface name with a
        dot. It reads the files under /proc/sys with the exact command `grep -H ^ -- <the files>` as the
        SSH user. A file that only root can read (for example net.ipv4.tcp_fastopen_key) raises
        CommandFailed.

        The Limits of Nodes apply:
        - With allowed_file_paths, the file of each name must match a pattern, as in node.file(). The
          check uses the text of the path only: /proc/sys has no symlinks.

        Returns:
            The value of each name, as the name was given. A value of more than one line has a newline between the
            lines. The value is None if the kernel has no such sysctl. No names give {}, and nothing runs.

        Raises:
            InvalidValue: a name has a wrong form. Nothing runs.
            Refused: the limits refuse the file of a name. Nothing runs.
            CommandFailed: grep fails for a cause other than a missing file, for example "Permission denied"
                or "Is a directory" (the name of a group of sysctls).
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time.
            TypeError: `names` is not a list of str. Nothing runs."""
        paths = {name: _values.sysctl_path(name) for name in _values.texts(names, "names")}
        for name, path in paths.items():
            why = self.limits.path_refusal(path, "allowed_file_paths")
            if why:
                raise Refused(f"{self.name}: sysctl {name} ({path}): {why}")
        if not paths:
            return {}
        files = self._grep_files(sorted(set(paths.values())))
        return {name: _joined(files[path]) for name, path in paths.items()}

    def set_sysctl(self, name: str, value: str) -> Handle:
        """Write one kernel parameter (sysctl) of the host network namespace. It needs root: it runs under sudo.
        1. sysctl([name]) reads the old value as the SSH user.
        2. The exact command `tee -- <the file under /proc/sys>` under sudo writes `value` and a newline.
        It writes the file itself, as `sysctl -w` does. sysctl -w exits with 255 for each failure, and 255 is
        also the failure of ssh. The name has the forms of sysctl(): "net.ipv4.ip_forward" or
        "net/ipv4/conf/eth0.100/rp_filter". The value is text, as sysctl() gives it, for example "1" or
        "32768\\t60999". The kernel checks the value.

        The Limits of Nodes apply:
        - Limits.read_only refuses the call first.
        - With allowed_file_paths, the file of the name must match a pattern, as in sysctl(). The read of the
          old value does this check.

        Returns:
            A Handle. Its undo() writes the old value back with the same command. undo() raises
            CommandFailed, Unreachable or WaitTimeout as the write.

        Raises:
            Refused: Limits.read_only is True, or the limits refuse the file of the name. Nothing runs, and
                nothing changes.
            InvalidValue: the name has a wrong form, or the value has a NUL, a newline or a lone surrogate.
                Nothing runs.
            TypeError: the name or the value is not a str. Nothing runs.
            NotFound: the kernel has no such sysctl. Nothing changes.
            CommandFailed: the read fails (see sysctl()), or tee fails, for example "Invalid argument" (the
                kernel refuses the value) or "Permission denied" (a read-only sysctl).
            Unreachable: SSH does not reach the node.
            WaitTimeout: a command does not end in time."""
        refuse_write(self.limits, self.name, "set_sysctl()")
        path = _values.sysctl_path(name)
        _values.sysctl_value(value)
        old = self.sysctl([name])[name]
        if old is None:
            raise NotFound(f"{self.name}: no sysctl {name} ({path})")
        self._write_sysctl(name, path, value)
        return Handle(lambda: self._write_sysctl(name, path, old))

    def _write_sysctl(self, name: str, path: str, value: str) -> None:
        """Write `value` and a newline to the sysctl file `path` with the exact command `tee -- <path>` under
        sudo. Returns nothing. Raises CommandFailed if tee fails, and Unreachable or WaitTimeout from the
        command."""
        log.info("%s: set sysctl %s to %r", self.name, name, value)
        self.run(["tee", "--", path], sudo=True, stdin=value + "\n")

    def netns_of(self, pid: int) -> NetNS:
        """The network namespace of a process on the node, for example the main process of a container
        (`docker inspect -f '{{.State.Pid}}' <container>`). Its commands enter the namespace with the exact command
        `nsenter --net=/proc/<pid>/ns/net -- <argv>` under sudo, as for a pod. Nothing runs now. Each call of the
        NetNS raises NotFound if the process does not exist then. The kernel can give the pid to a new process
        later: the NetNS then enters the namespace of that process.

        Returns:
            The NetNS. Its label is "<node>/pid:<pid>".

        Raises:
            InvalidValue: pid is not 1 to 4194304 (the most pid of Linux).
            TypeError: pid is not an int. A bool is not an int here."""
        return NetNS(self, pid=pid)

    def load_module(self, name: str) -> Handle:
        """Load a kernel module and the modules that it needs. It needs root: it runs the exact command
        `modprobe -- <name>` under sudo, with no module options. modprobe also uses the options of
        /etc/modprobe.d.
        1. Limits.read_only refuses the call first.
        2. The check of the name.
        3. kernel_modules() reads the old state. /proc/modules writes "_" for "-": the method compares the
           names with "_".
        4. The change. For a module that is loaded, modprobe changes nothing.

        Returns:
            A Handle. If the module was not loaded, its undo() runs `modprobe -r -- <name>`: modprobe -r also
            unloads each module that it needs and that no other module uses. If the module was loaded, undo()
            does nothing: the call did not load it. A module that is built into the kernel is never in
            /proc/modules: its undo() fails with CommandFailed ("is builtin"). undo() raises CommandFailed
            (for example "is in use"), Unreachable or WaitTimeout as the change.

        Raises:
            Refused: Limits.read_only is True. Nothing runs.
            InvalidValue: the name is not 1 to 55 letters, digits, "_" and "-". Nothing runs.
            TypeError: the name is not a str. Nothing runs.
            NotFound: the node has no module of the name: modprobe says "Module <name> not found". Nothing
                changes.
            CommandFailed: cat of /proc/modules fails, or modprobe fails for another cause.
            JSONError: a line of /proc/modules has a wrong form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: a command does not end in time."""
        refuse_write(self.limits, self.name, "load_module()")
        _values.module_name(name)
        loaded = _module_loaded(self.kernel_modules(), name)
        self._modprobe(["modprobe", "--", name], name)
        if loaded:
            return Handle()
        return Handle(lambda: self._modprobe(["modprobe", "-r", "--", name], name))

    def unload_module(self, name: str) -> Handle:
        """Unload a kernel module, and each module that it needs and that no other module uses. It needs root:
        it runs the exact command `modprobe -r -- <name>` under sudo.
        1. Limits.read_only refuses the call first.
        2. The check of the name.
        3. kernel_modules() reads the old state. /proc/modules writes "_" for "-": the method compares the
           names with "_".
        4. The change. For a module that is not loaded, modprobe -r changes nothing.

        Returns:
            A Handle. If the module was loaded, its undo() runs `modprobe -- <name>`: the module loads with the
            options of /etc/modprobe.d, not with values that were changed at run time. If the module was not
            loaded, undo() does nothing: the call did not unload it. undo() raises NotFound, CommandFailed,
            Unreachable or WaitTimeout as the change.

        Raises:
            Refused: Limits.read_only is True. Nothing runs.
            InvalidValue: the name is not 1 to 55 letters, digits, "_" and "-". Nothing runs.
            TypeError: the name is not a str. Nothing runs.
            NotFound: the node has no module of the name: modprobe says "Module <name> not found". Nothing
                changes.
            CommandFailed: cat of /proc/modules fails, or modprobe fails for another cause, for example
                "is in use" or "is builtin".
            JSONError: a line of /proc/modules has a wrong form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: a command does not end in time."""
        refuse_write(self.limits, self.name, "unload_module()")
        _values.module_name(name)
        loaded = _module_loaded(self.kernel_modules(), name)
        self._modprobe(["modprobe", "-r", "--", name], name)
        if not loaded:
            return Handle()
        return Handle(lambda: self._modprobe(["modprobe", "--", name], name))

    def _modprobe(self, argv: "builtins.list[str]", name: str) -> None:
        """Run a modprobe command under sudo. Returns nothing. Raises NotFound if the node has no module of the
        name, CommandFailed if modprobe fails for another cause, and Unreachable or WaitTimeout from the
        command."""
        log.info("%s: %s", self.name, shlex.join(argv))
        res = self.run(argv, sudo=True, check=False)
        if says(res.rc, res.stderr, NO_KERNEL_MODULE):
            raise NotFound(f"{self.name}: no kernel module {name}: {res.stderr.strip()}")
        if not res.ok:
            raise CommandFailed(self.name, shlex.join(argv), res)

    def _grep_files(self, paths: "builtins.list[str]") -> dict[str, "builtins.list[str] | None"]:
        """Read small text files with the exact command `grep -H ^ -- <paths>` as the SSH user. A path has no
        ":". Returns the lines of each path, or None for a file that does not exist. Raises CommandFailed if
        grep fails for another cause (also when it reads the other files), and Unreachable or WaitTimeout
        from the command."""
        cmd = ["grep", "-H", "^", "--", *paths]
        res = self.run(cmd, check=False)
        files, other = grep_files(res.stdout, res.stderr, paths)
        missing = any(lines is None for lines in files.values())
        if res.rc not in (0, 1, 2) or other or (res.rc == 2 and not missing):
            raise CommandFailed(self.name, shlex.join(cmd), res)
        return files

    def cgroup_version(self) -> int:
        """The cgroup version that the node uses: 2 for the unified hierarchy, 1 for the legacy or the
        hybrid hierarchy. It reads the filesystem type of /sys/fs/cgroup with the exact command
        `stat -f -c %T /sys/fs/cgroup` as the SSH user: "cgroup2fs" is 2, "tmpfs" is 1. A hybrid system
        has tmpfs with cgroup2 only at /sys/fs/cgroup/unified: that is 1. The method does not read the
        kernel command line: a parameter there is only a request, and the mount shows the fact.

        Returns:
            1 or 2.

        Raises:
            CommandFailed: stat fails.
            JSONError: the filesystem type is not cgroup2fs or tmpfs.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time."""
        fstype = self.run(["stat", "-f", "-c", "%T", "/sys/fs/cgroup"]).stdout.strip()
        if fstype == "cgroup2fs":
            return 2
        if fstype == "tmpfs":
            return 1
        raise JSONError(f"{self.name}: stat -f /sys/fs/cgroup: an unexpected filesystem type {fstype!r}")

    def mlnx_ofed_version(self) -> str:
        """The version of the installed Mellanox OFED, for example "MLNX_OFED_LINUX-5.8-1.1.2.1". It runs the
        exact command `ofed_info -s` as the SSH user. A tool that is not installed is a failure, as for each
        command of ktest-api: node.dpkg.package() tells if a package of OFED is installed.

        Returns:
            The version.

        Raises:
            CommandFailed: ofed_info fails, also when it is not installed (exit code 127).
            JSONError: ofed_info gives no version.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time."""
        version = self.run(["ofed_info", "-s"]).stdout.strip().rstrip(":")
        if not version:
            raise JSONError(f"{self.name}: ofed_info -s gives no version")
        return version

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
            The Result: rc, stdout, stderr and the duration. With check=False, also a Result whose rc is
            not 0. The rc is -1 if a signal stopped the ssh client.

        Raises:
            InvalidValue: cmd is a list and cwd is given, cmd or cwd has a NUL or a lone surrogate, or
                `timeout` is not a duration. Nothing runs.
            TypeError: sudo or check is not a bool, or cwd, or a part of cmd, is not a str. Nothing runs.
            CommandFailed: check=True and the exit code is not 0 (and not 255).
            NotFound: cwd is not a directory on the node, also with check=False.
            Unreachable: SSH does not reach the node, or the exit code is 255. ssh gives 255 for its own
                failure, so a command that exits with 255 also gives Unreachable.
            WaitTimeout: the command does not end in `timeout`. ktest-api kills the local ssh client."""
        _values.boolean(sudo, "sudo")
        _values.boolean(check, "check")
        _values.text(cwd, "cwd")
        if stdin is not None and not isinstance(stdin, (str, bytes)):
            raise TypeError(f"{self.name}: stdin must be a str, bytes or None, not {type(stdin).__name__}")
        if isinstance(cmd, list):
            if cwd:
                raise InvalidValue(f"{self.name}: an exact command (a list) has no cwd: it runs with no shell")
            res = self._exec(cmd, sudo, timeout, stdin)
            if check and not res.ok:
                raise CommandFailed(self.name, shlex.join(cmd), res)
            return res
        if not isinstance(cmd, str):
            raise TypeError(f"{self.name}: cmd must be a str or a list of str, not {type(cmd).__name__}")
        full = cmd
        marker = f"ktest-api: {cwd} is not a directory on {self.name}"
        if cwd:
            where = "." if cwd == "~" else cwd.removeprefix("~/")  # the command starts in the home directory
            full = f"cd -- {shlex.quote(where)} 2>/dev/null || {{ echo {shlex.quote(marker)} >&2; exit 1; }}\n{cmd}"
        res = self._exec(full, sudo, timeout, stdin)
        if cwd and res.rc == 1 and has_line(res.stderr, marker):
            raise NotFound(marker.removeprefix("ktest-api: "))
        if check and not res.ok:
            raise CommandFailed(self.name, cmd, res)
        return res

    def _exec(
        self,
        cmd: str | list[str],
        sudo: bool,
        timeout: Duration,
        stdin: str | bytes | None,
        deadline: Deadline | None = None,
    ) -> Result:
        """Returns the Result of the command, also when its exit code is not 0. Raises InvalidValue if
        timeout is not a duration, Unreachable if SSH does not reach the node (or the exit code is 255),
        and WaitTimeout if the command does not end in time."""
        when = deadline if deadline is not None else Deadline(seconds(timeout))
        res = self._ssh.run(when, self._spec, cmd, sudo, stdin or "")
        return Result(res.rc, res.stdout, res.stderr, res.duration)

    def boot_id(self) -> str:
        """The boot ID of the node, from /proc/sys/kernel/random/boot_id.

        Returns:
            The boot ID.

        Raises:
            CommandFailed: cat fails.
            JSONError: the boot ID is empty.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in 30 s."""
        return self._ssh.boot_id(Deadline(30), self._spec)

    def reachable(self, timeout: Duration = 30) -> bool:
        """Tells if the node answers over SSH now.

        Returns:
            True if the exact command `true` runs on the node and exits with 0. False if SSH does not reach the node, or
            the command does not end in `timeout`: for example, the node is down or reboots.

        Raises:
            InvalidValue: `timeout` is not a duration."""
        try:
            return self.run(["true"], sudo=False, timeout=timeout, check=False).ok
        except (Unreachable, WaitTimeout):
            return False

    def reboot(self, via: Callable[[], object] | None = None, timeout: Duration = "15m") -> Boot:
        """Reboot the node in three steps:
        1. ktest-api reads the boot ID.
        2. via() starts the reboot. It returns when the reboot is started, and raises an exception if
           the reboot did not start. Default: the exact command `systemd-run --quiet --on-active=2
           --timer-property=AccuracySec=1s systemctl reboot` under sudo. The reboot starts 2 s later.
        3. ktest-api waits for a new boot ID. It reads the boot ID each 3 s. Each read ends by `timeout`, so
           the wait does not run past `timeout`.
        It does not ask for a confirmation, and it does not check the other nodes. For example:
            node.reboot(via=lambda: osb.cold_boot(node))
            node.reboot(via=lambda: subprocess.run(["./bmc-cycle.sh", node.address], check=True))

        Returns:
            The Boot, when the node answers with a new boot ID.

        Raises:
            InvalidValue: `timeout` is not a duration, or it is negative. Nothing runs.
            TypeError: `timeout` is not a str, an int or a float, or `via` is not a function or None. Nothing
                runs.
            Unreachable: SSH does not reach the node before the reboot, or during the default start.
            WaitTimeout: the node does not come back with a new boot ID in `timeout`. .result.state tells the
                last read: {"boot_id": <the boot ID of the last read>} or {"error": <the failure of the last
                read>}, and "down_seen" (True if a read failed). Also: the read of the boot ID before the
                reboot, or the default start, does not end in time.
            CommandFailed: cat of the boot ID fails before the reboot, or the default start (systemd-run)
                fails.
            JSONError: the boot ID before the reboot is empty.
            Refused: Limits.read_only is True. Nothing runs, and via() is not called.
            An exception of via() goes to the caller as it is. While ktest-api waits for the new boot
            ID, it ignores each failure of the read: the node is down."""
        refuse_write(self.limits, self.name, "reboot()")
        limit_s = seconds(timeout)
        if via is not None:
            _values.function(via, "via")
        name = _start_name(via) if via else "ssh"
        old = self.boot_id()
        requested = time.monotonic()
        wait = Deadline(limit_s)
        log.info("rebooting %s via %s (boot_id %s)", self.name, name, old)
        if via is None:
            res = self._exec(SSH_REBOOT, True, 60, None, wait.capped(60))
            if not res.ok:
                raise CommandFailed(self.name, shlex.join(SSH_REBOOT), res)
        else:
            via()
        issued = timestamp()
        down: str | None = None
        last: dict[str, Any] = {"boot_id": old}
        while True:
            try:
                new = self._ssh.boot_id(wait.capped(30), self._spec)  # a read ends by `timeout`
            except Error as e:
                last = {"error": str(e)}
                if down is None:
                    down = timestamp()
                    log.info("%s is down", self.name)
            else:
                last = {"boot_id": new}
                if new != old:
                    after = time.monotonic() - requested
                    log.info("%s is back with boot_id %s, %.0fs after the request", self.name, new, after)
                    return Boot(self.name, old, new, issued, down, timestamp())
            if wait.expired():
                state = {**last, "down_seen": down is not None}
                raise WaitTimeout(
                    f"reboot of {self.name}: a new boot ID", WaitResult(False, time.monotonic() - requested, state)
                )
            wait.sleep(3)

    def pull(self, remote: str, local: str, timeout: Duration = 300) -> None:
        """Copy the files in the node directory `remote` to the local directory `local` (tar over SSH, under
        sudo). pull() copies only the regular files inside `remote`.

        The Limits of Nodes apply:
        - With allowed_file_paths, `remote` must be absolute and normalized, and match a pattern. Then
          `realpath -e -- <remote>` resolves it on the node, and the real path must also match a pattern.
        - Each regular file in the archive (below the real path) must also match a pattern. Else pull writes
          no local file.

        Raises:
            InvalidValue: `timeout` is not a duration, `remote` is not an absolute path, or `remote` or
                `local` has a NUL or a lone surrogate. Nothing runs.
            TypeError: `remote` or `local` is not a str. Nothing runs.
            Refused: the limits refuse `remote`, its real path, or a file in it. pull() writes no local file.
            NotFound: `remote` does not exist on the node: realpath tells it, or tar fails and then
                `stat -L -- <remote>` under sudo tells that the directory is not there.
            CommandFailed: tar fails on the node and the directory exists (for example, a program removes
                a file while tar reads it), or stat fails.
            JSONError: the output of tar is not a tar archive.
            Error: ktest-api cannot write a local file or directory. The files that it wrote before stay.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in `timeout` (at most Limits.max_seconds)."""
        _values.absolute_path(remote, "remote")
        _values.plain_text(local, "local")
        deadline = Deadline(at_most(seconds(timeout), self.limits.max_seconds))
        real = self._checked_path(remote, "allowed_file_paths", True, deadline)
        if real is None:
            raise NotFound(f"{self.name}: no directory {remote}")
        res = self._ssh.run(deadline, self._spec, ["tar", "-C", real, "-cf", "-", "."], True)
        if res.rc not in (0, 127) and not self._exists(real, sudo=True, deadline=deadline):
            raise NotFound(f"{self.name}: no directory {remote}")
        if res.rc != 0:
            raise CommandFailed(self.name, f"tar -C {remote} -cf - .", Result(res.rc, "", res.stderr, res.duration))
        try:
            with tarfile.open(fileobj=io.BytesIO(res.raw_stdout), mode="r:") as tar:
                members = tar.getmembers()
                self._check_members(remote, real, members)
                os.makedirs(local, exist_ok=True)
                for member in members:
                    _write_member(tar, member, local)
        except tarfile.TarError as e:
            raise JSONError(f"{self.name}: tar -C {remote}: the output is not a tar archive: {e}") from e
        except OSError as e:
            raise Error(f"{self.name}: pull {remote} to {local}: {e}") from e

    def _check_members(self, remote: str, real: str, members: "builtins.list[tarfile.TarInfo]") -> None:
        """Enforce allowed_file_paths on each regular file of a pull archive. `real` is the real path of
        `remote`. Without the limit, it checks nothing. Returns nothing.

        Raises:
            Refused: the limit refuses a regular file of the archive."""
        for member in members:
            name = os.path.normpath(member.name)
            if not (member.isreg() and _is_local(name)):
                continue  # _write_member skips it
            path = posixpath.join(real, name)
            why = self.limits.path_refusal(path, "allowed_file_paths")
            if why:
                raise Refused(f"{self.name}: {remote}: the file {path}: {why}")

    def replace_file(self, path: str, content: bytes, mode: str = "0644") -> Handle:
        """Replace the file at `path` with `content`, under sudo. ktest-api writes the new file next to `path`
        and renames it to `path`. Thus a running program does not change ("Text file busy"), and no reader
        sees a partial file. The original file stays on the node as a hard link (.<name>.ktest-orig).
        handle.undo() and restore_file(path) move it back.

        Returns:
            A Handle. Its undo() calls restore_file(path): it moves the original back to `path`. undo()
            raises NotFound if the original is gone (for example, an earlier restore_file moved it back),
            and CommandFailed, Unreachable or WaitTimeout as restore_file. After a failed undo(), a second
            undo() tries again.

        Raises:
            InvalidValue: `mode` is not an octal file mode, for example "0644", or `path` is not an absolute
                path or has a NUL or a lone surrogate. Nothing runs.
            NotFound: `path` does not exist. Nothing changes.
            CommandFailed: a file is mounted over `path`, the original of an earlier replace_file is still
                there (call restore_file first), or a write, check, link or rename fails. ktest-api removes
                the new file in each case.
            Unreachable: SSH does not reach the node.
            WaitTimeout: a command does not end in time (60 s; 300 s for the write).
            Refused: Limits.read_only is True. Nothing runs.
            TypeError: `path` or `mode` is not a str, or `content` is not bytes. Nothing runs."""
        refuse_write(self.limits, self.name, "replace_file()")
        _values.file_mode(mode)
        new, orig = _replace_paths(path)
        _values.instance(content, bytes, "content")
        self._expect_file(path)
        mounted = self.run(["grep", "-qF", "--", f" {path} ", "/proc/self/mountinfo"], sudo=True, check=False)
        if mounted.rc != 1:  # 0: grep finds the path; 2: grep fails
            cause = f"a file is mounted over {path}" if mounted.ok else mounted.stderr
            mounted = Result(mounted.rc, mounted.stdout, cause, mounted.duration)
            raise CommandFailed(self.name, f"grep -qF -- ' {path} ' /proc/self/mountinfo", mounted)
        if self._exists(orig, sudo=True):
            cause = f"an earlier replace_file of {path} is not restored (call restore_file)"
            raise CommandFailed(self.name, shlex.join(["stat", "-L", "--", orig]), Result(0, "", cause, 0.0))
        linked = False
        try:
            self.run(["dd", f"of={new}", "bs=1M", "status=none"], stdin=content, timeout=300, sudo=True)
            self.run(["chmod", mode, "--", new], sudo=True)
            written = self.run(["sha256sum", "--", new], sudo=True)
            sha = hashlib.sha256(content).hexdigest()
            if written.stdout.split()[:1] != [sha]:
                cause = f"the checksum of {new} is not {sha}: {written.stdout.strip()}"
                raise CommandFailed(self.name, f"sha256sum -- {new}", Result(1, written.stdout, cause, 0.0))
            self.run(["ln", "--", path, orig], sudo=True)
            linked = True
            self.run(["mv", "-f", "--", new, path], sudo=True)
        except Exception:
            try:
                self.run(["rm", "-f", "--", *([new, orig] if linked else [new])], sudo=True, check=False)
            except Error:
                pass  # keep the original failure
            raise
        return Handle(lambda: self.restore_file(path))

    def restore_file(self, path: str, ignore_not_found: bool = False) -> None:
        """Move the original of an earlier replace_file back to `path`, under sudo. It also removes a new
        file that a stopped replace_file left. With ignore_not_found=True, no original is not an error: the
        call changes nothing more and returns. ignore_not_found skips only NotFound. A cleanup uses it.

        Raises:
            NotFound: there is no original of an earlier replace_file (not with ignore_not_found=True).
            CommandFailed: the check or the move fails, also with ignore_not_found=True.
            Unreachable: SSH does not reach the node.
            WaitTimeout: a command does not end in time.
            Refused: Limits.read_only is True. Nothing runs.
            InvalidValue: `path` is not an absolute path, or it has a NUL or a lone surrogate. Nothing runs.
            TypeError: ignore_not_found is not a bool, or `path` is not a str. Nothing runs."""
        refuse_write(self.limits, self.name, "restore_file()")
        _values.boolean(ignore_not_found, "ignore_not_found")
        new, orig = _replace_paths(path)
        self.run(["rm", "-f", "--", new], sudo=True, check=False)
        if not self._exists(orig, sudo=True):
            if ignore_not_found:
                return
            raise NotFound(f"{self.name}: no original of {path} to restore (no earlier replace_file)")
        self.run(["mv", "-f", "--", orig, path], sudo=True)

    def _expect_file(self, path: str) -> None:
        """Check that `path` exists, with _exists() under sudo. Returns nothing. Raises NotFound if the path
        does not exist, CommandFailed if stat fails for another cause, and Unreachable or WaitTimeout from
        SSH."""
        if not self._exists(path, sudo=True):
            raise NotFound(f"{path} does not exist on {self.name}")

    def _exists(self, path: str, sudo: bool, deadline: Deadline | None = None) -> bool:
        """Tell if the path exists: `stat -L -- <path>`. Only "No such file" or "Not a directory" in the
        stderr of stat is "not there" (path_not_there). Returns True or False. Raises CommandFailed for each
        other failure (for example "Permission denied", or sudo needs a password), and Unreachable or
        WaitTimeout from SSH."""
        cmd = ["stat", "-L", "--", path]
        res = self._exec(cmd, sudo, 60, None, deadline)
        if res.ok:
            return True
        if path_not_there(res.rc, res.stderr):
            return False
        raise CommandFailed(self.name, shlex.join(cmd), res)

    def _checked_path(self, path: str, limit: PathField, sudo: bool, deadline: Deadline | None = None) -> str | None:
        """Enforce the path limit `limit` of Limits before a read. Without the limit, it checks nothing and
        runs nothing. With the limit, the path must be absolute and normalized, and match a pattern. Then
        `realpath -e -- <path>` resolves the path on the node (under sudo with sudo=True). The real path
        must also match a pattern. Thus a symlink cannot lead to a path that the limit refuses.

        Returns:
            The path to read: the real path with the limit, the path itself without it. None if the
            path does not exist (only with the limit).

        Raises:
            Refused: the limit refuses the path or its real path.
            CommandFailed: realpath fails for a cause other than "No such file" or "Not a directory".
            JSONError: the output of realpath is not one absolute path.
            Unreachable: SSH does not reach the node.
            WaitTimeout: realpath does not end in time."""
        if self.limits.path_patterns(limit) is None:
            return path
        why = self.limits.path_refusal(path, limit)
        if why:
            raise Refused(f"{self.name}: {path}: {why}")
        real = self._resolve(path, sudo, deadline)
        if real is None:
            return None
        why = self.limits.path_refusal(real, limit)
        if why:
            raise Refused(f"{self.name}: {path} is {real}: {why}")
        return real

    def file(
        self, path: str, sudo: bool = False, timeout: Duration = 60, max_bytes: int | None = None
    ) -> FileContent | None:
        """Read a file. It changes nothing. A sysctl is also a file:
        node.file("/proc/sys/net/ipv4/ip_forward"). It reads as the SSH user. With sudo=True, it reads
        under sudo.

        The read is one of these exact commands (with sudo=True, after `sudo -n --`):
        - Without max_bytes: `cat -- <path>`.
        - With max_bytes: `head -c <max_bytes + 1> -- <path>`. The content has at most max_bytes bytes.
          .truncated tells if the file is longer.
        `timeout -k 2 <timeout>` comes before the read, and before sudo. Thus the node ends a read that
        blocks (a FIFO). <timeout> has three decimals, for example 60.000.
        timeout: the time for the read, at most Limits.max_seconds.

        The Limits of Nodes apply:
        - With allowed_file_paths, the path must be absolute and normalized, and match a pattern. Then
          `realpath -e -- <path>` resolves the path on the node, and the real path must also match a
          pattern. Thus a symlink cannot lead to a path that the limits refuse.
        - With allowed_file_paths, the read uses the real path. Thus a change of a symlink after the
          check has no effect. FileContent.path is the given path.

        Returns:
            The FileContent, or None if the file does not exist: the stderr of the read (or of realpath)
            has "No such file" or "Not a directory" (a text match). Each other failure raises
            CommandFailed.

        Raises:
            InvalidValue: the path is not an absolute path or has a NUL or a lone surrogate, timeout is not
                a duration, or max_bytes is less than 1. Nothing runs.
            TypeError: sudo is not a bool, max_bytes is not an int, or the path is not a str. Nothing runs.
            Refused: the limits refuse the path or its real path. The node reads nothing.
            CommandFailed: the file exists but ktest-api cannot read it (for example, it is a directory or
                access is denied), or realpath fails.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the read does not end in `timeout` (for example, a FIFO blocks it)."""
        _values.boolean(sudo, "sudo")
        _values.absolute_path(path, "the path")
        limit_s = at_most(seconds(timeout), self.limits.max_seconds)
        assert limit_s is not None  # seconds() gives a float
        _values.optional_count(max_bytes, "max_bytes")
        deadline = Deadline(limit_s)
        target = self._checked_path(path, "allowed_file_paths", sudo, deadline)
        if target is None:
            return None
        read = ["cat"] if max_bytes is None else ["head", "-c", str(max_bytes + 1)]
        cmd = [*read, "--", target]
        res = self._ssh.run(deadline, self._spec, cmd, sudo, end_on_node=True)
        if res.rc == 0:
            data = res.raw_stdout
            size = max_bytes if max_bytes is not None else len(data)
            return FileContent(path, data[:size].decode(errors="replace"), len(data) > size)
        if path_not_there(res.rc, res.stderr):
            return None
        raise CommandFailed(self.name, shlex.join(cmd), Result(res.rc, res.stdout, res.stderr, res.duration))

    def has_file(self, path: str, sudo: bool = False) -> bool:
        """Tells if the path exists on the node (a file, a directory or a different type). It runs the exact
        command `stat -L -- <path>` as the SSH user. With sudo=True, it runs under sudo. A symlink to a
        missing path does not exist.

        The Limits of Nodes apply, as in node.file(): with allowed_file_paths, the path and its real path
        (`realpath -e`) must match a pattern, and stat runs on the real path.

        Returns:
            True if the path exists. False if not: the stderr of stat (or of realpath) has "No such file" or
            "Not a directory" (a text match, for example /etc/hostname/x).

        Raises:
            InvalidValue: the path is not an absolute path, or it has a NUL or a lone surrogate. Nothing runs.
            TypeError: sudo is not a bool, or the path is not a str. Nothing runs.
            Refused: the limits refuse the path or its real path.
            CommandFailed: stat or realpath fails for another cause, for example "Permission denied" (the SSH
                user cannot search a directory of the path: use sudo=True), or sudo needs a password.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time."""
        _values.boolean(sudo, "sudo")
        target = self._checked_path(_values.absolute_path(path, "the path"), "allowed_file_paths", sudo)
        return target is not None and self._exists(target, sudo)

    def real_path(self, path: str, sudo: bool = False) -> str | None:
        """The absolute path with no symlinks, "." or "..". It runs the exact command
        `realpath -e -- <path>` as the SSH user. With sudo=True, it runs under sudo. "Permission denied"
        raises CommandFailed: it is not "not there".

        The Limits of Nodes apply: with allowed_file_paths, the path must be normalized and match a
        pattern before realpath runs, and the real path must also match a pattern.

        Returns:
            The real path, or None if the path does not exist: realpath fails and its stderr contains
            "No such file" or "Not a directory".

        Raises:
            InvalidValue: the path is not an absolute path, or it has a NUL or a lone surrogate. Nothing runs.
            TypeError: sudo is not a bool, or the path is not a str. Nothing runs.
            Refused: the limits refuse the path (realpath does not run) or the real path.
            CommandFailed: realpath fails for another cause, for example no access.
            JSONError: the output of realpath is not one absolute path.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time."""
        _values.boolean(sudo, "sudo")
        _values.absolute_path(path, "the path")
        why = self.limits.path_refusal(path, "allowed_file_paths")
        if why:
            raise Refused(f"{self.name}: {path}: {why}")
        real = self._resolve(path, sudo)
        why = self.limits.path_refusal(real, "allowed_file_paths") if real is not None else None
        if why:
            raise Refused(f"{self.name}: {path} is {real}: {why}")
        return real

    def _resolve(self, path: str, sudo: bool, deadline: Deadline | None = None) -> str | None:
        """Returns the real path of `realpath -e -- <path>`, or None if the path does not exist (the stderr
        has "No such file" or "Not a directory"). It checks no limit. Raises CommandFailed if realpath fails
        for another cause, JSONError if its output is not an absolute path, and Unreachable or WaitTimeout
        from SSH."""
        res = self._exec(["realpath", "-e", "--", path], sudo, 60, None, deadline)
        if res.ok:
            real = res.stdout.strip()
            if not real.startswith("/") or "\n" in real:
                raise JSONError(f"{self.name}: realpath -e -- {path}: not an absolute path: {res.stdout[:200]!r}")
            return real
        if path_not_there(res.rc, res.stderr):
            return None
        raise CommandFailed(self.name, f"realpath -e -- {path}", res)

    def processes(self, comm: str, raw: bool = False) -> "builtins.list[Process]":
        """The processes whose command name (comm, at most 15 characters) matches the regexp `comm`. For
        example: node.processes(r"^(iptables|ip6tables|portmap)$"). It runs the exact command
        `ps -eo pid=,ppid=,etimes=,stat=,comm:15=,args=` as the SSH user, with no shell. For a zombie, ps
        shows "<comm> <defunct>": the comm comes from the args "[<comm>] <defunct>".
        raw=True: .raw holds what the source sent. Else .raw is None.

        Returns:
            The matching processes. The list is empty if no process matches.

        Raises:
            InvalidValue: `comm` is not a valid regexp. Nothing runs.
            TypeError: raw is not a bool, or `comm` is not a str. Nothing runs.
            CommandFailed: ps fails.
            JSONError: ps prints no line (ps itself is a process), or a line of ps has a wrong form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time."""
        _values.boolean(raw, "raw")
        try:
            pattern = re.compile(_values.text(comm, "comm"))
        except re.error as e:
            raise InvalidValue(f"{self.name}: processes({comm!r}): not a valid regexp: {e}") from e
        found: builtins.list[Process] = []
        lines = self.run(["ps", "-eo", "pid=,ppid=,etimes=,stat=,comm:15=,args="], sudo=False).lines()
        if not lines:
            raise JSONError(f"{self.name}: ps: no line: ps itself is a process")
        # comm has at most 15 characters, but it can contain spaces: ps pads it to 15.
        for line in lines:
            try:
                pid, ppid, age, state, rest = line.split(None, 4)
                name, cmdline = rest[:15].rstrip(), rest[15:].strip()
                zombie = ZOMBIE_ARGS.fullmatch(cmdline) if state.startswith("Z") else None
                if zombie:
                    name = zombie.group(1)  # ps shows "<comm> <defunct>" cut to 15 characters
                process = Process(int(pid), int(ppid), float(age), name, state, cmdline)
            except ValueError as e:
                raise JSONError(f"{self.name}: ps: a line of a wrong form: {line!r}") from e
            if pattern.search(name):
                data = {"pid": pid, "ppid": ppid, "etimes": age, "stat": state, "comm": name, "args": cmdline}
                found.append(dataclasses.replace(process, raw=raw_data(raw, data)))
        return found

    def filesystems(self, raw: bool = False) -> "builtins.list[Filesystem]":
        """The mounted filesystems of the node, with their size and inodes. It runs the exact command
        `env LC_CTYPE=C.UTF-8 df -B1 --output=<DF_FIELDS>` (GNU df) as the SSH user.
        df exits with 1 if it cannot read a mount, for example "df: /run/user/1000/doc: Operation not
        permitted". It still writes the other mounts. Then the result has the other mounts.
        raw=True: .raw holds what the source sent. Else .raw is None.

        Returns:
            One Filesystem for each mount that df can read.

        Raises:
            CommandFailed: df exits with a code other than 0. The one exception is the exit code 1 with at
                least one mount, when each stderr line is about one mount.
            JSONError: the output of df has no header line, or a line has a wrong form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time, for example if a mount does not answer.
            TypeError: raw is not a bool. Nothing runs."""
        _values.boolean(raw, "raw")
        res = self.run(DF_COMMAND, sudo=False, check=False)
        rows = len(res.stdout.splitlines()) > 1
        if not res.ok and not (res.rc == 1 and rows and only(res.rc, res.stderr, DF_MOUNT_ERROR)):
            raise CommandFailed(self.name, shlex.join(DF_COMMAND), res)
        return parse_df(res.stdout, raw)

    def mounts(self, raw: bool = False) -> "builtins.list[Mount]":
        """The mounts of the node, in the mount namespace of the SSH session (the host). It runs the exact
        command `cat /proc/self/mountinfo` as the SSH user: each user can read it. The paths and the source
        have the octal escapes of the kernel decoded: "\\040" is a space. A caller filters the list, for
        example [m for m in node.mounts() if m.mount_point == "/opt/cni/bin/portmap"].
        raw=True: .raw holds the fields as the kernel wrote them. Else .raw is None.

        Returns:
            One Mount for each line of mountinfo, in the order of the file.

        Raises:
            CommandFailed: cat fails.
            JSONError: mountinfo has no line, or a line has a wrong form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time.
            TypeError: raw is not a bool. Nothing runs."""
        _values.boolean(raw, "raw")
        return _mountinfo(self.run(["cat", "/proc/self/mountinfo"], sudo=False).stdout, raw)

    def cni_configs(self, sudo: bool = True, raw: bool = False) -> "builtins.list[CniConfig] | None":
        """The CNI configuration files of the node: each file in /etc/cni/net.d with the extension .conf,
        .conflist or .json, in the order of their names. The container runtime (libcni) reads them in this
        order, and uses the first. Two kinds of exact commands run under sudo: containerd and kind make the
        directory with the mode 0700, so a normal SSH user cannot list it. With sudo=False, they run as the SSH
        user:
        - `find -L /etc/cni/net.d -mindepth 1 -maxdepth 1 ! -type d -printf '%f\\n'` lists the files.
        - node.file() reads each file. Thus the Limits of node.file() apply: with allowed_file_paths, a file
          that the limits refuse raises Refused.
        A .conflist file has a list of plugins. A .conf or a .json file is one plugin.
        raw=True: .raw holds the JSON object of the file. Else .raw is None.

        Returns:
            The files, sorted by name. The list is empty if the directory has no such file. None if the
            directory does not exist: the stderr of find has "No such file" or "Not a directory" (a text
            match), and `stat -L -- /etc/cni/net.d` tells that the directory is not there. A file that is
            deleted after the list is not in the result.

        Raises:
            Refused: the limits refuse the path of a file, or its real path.
            CommandFailed: find, stat or the read fails, for example "Permission denied" (with sudo=False).
            JSONError: a file is not a JSON object, a .conflist file has no list of plugins, or a plugin has
                no type.
            Unreachable: SSH does not reach the node.
            WaitTimeout: a command does not end in time.
            TypeError: sudo or raw is not a bool. Nothing runs."""
        _values.boolean(sudo, "sudo")
        _values.boolean(raw, "raw")
        argv = ["find", "-L", CNI_DIR, "-mindepth", "1", "-maxdepth", "1", "!", "-type", "d", "-printf", "%f\n"]
        res = self.run(argv, sudo=sudo, check=False)
        if path_not_there(res.rc, res.stderr) and not self._exists(CNI_DIR, sudo):
            return None
        if not res.ok:
            raise CommandFailed(self.name, shlex.join(argv), res)
        found = []
        for name in sorted(n for n in res.stdout.splitlines() if n.endswith(CNI_EXTENSIONS)):
            content = self.file(f"{CNI_DIR}/{name}", sudo=sudo)
            if content is not None:
                found.append(_cni_config(self.name, content.path, content.text, raw))
        return found

    def certificate(self, path: str, sudo: bool = False, raw: bool = False) -> Certificate | None:
        """The X.509 certificate in the file at path (PEM). It runs the exact command
        `openssl x509 -noout -subject -issuer -enddate -in <path>` as the SSH user: a certificate is public
        data. With sudo=True, openssl runs under sudo, for a file that only root can read (for example
        /etc/kubernetes/pki/*.crt on some nodes).

        The Limits of Nodes apply:
        - With allowed_certificate_paths, the path must be absolute and normalized, and match a pattern.
          Then `realpath -e -- <path>` resolves the path on the node, and the real path must also match a
          pattern. openssl runs only then.
        - With allowed_certificate_paths, openssl reads the real path. Thus a change of a symlink after the
          check has no effect. Certificate.path is the given path.
        raw=True: .raw holds what the source sent. Else .raw is None.

        Returns:
            The Certificate, or None if the file does not exist: openssl fails and its stderr contains
            "No such file" or "Not a directory" (or realpath tells it).

        Raises:
            InvalidValue: the path is not an absolute path, or it has a NUL or a lone surrogate. Nothing runs.
            TypeError: sudo or raw is not a bool, or the path is not a str. Nothing runs.
            Refused: the limits refuse the path or its real path. openssl does not run.
            CommandFailed: openssl fails for another cause, for example no read access or no openssl on the
                node (exit code 127), or realpath fails.
            JSONError: the output of openssl has no subject, issuer or end date.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time."""
        _values.boolean(sudo, "sudo")
        _values.boolean(raw, "raw")
        _values.absolute_path(path, "the path")
        target = self._checked_path(path, "allowed_certificate_paths", sudo)
        if target is None:
            return None
        cmd = ["openssl", "x509", "-noout", "-subject", "-issuer", "-enddate", "-in", target]
        res = self.run(cmd, check=False, sudo=sudo)
        if not res.ok and path_not_there(res.rc, res.stderr):
            return None
        if not res.ok:
            raise CommandFailed(self.name, shlex.join(cmd), res)
        return parse_x509(path, res.stdout, raw)


class NodeGroup(builtins.list[Node]):
    """A list of nodes that can run a function on all of them at the same time."""

    def run(self, fn: Callable[[Node], T]) -> builtins.list[T]:
        """Call fn(node) on each node at the same time, in one thread for each node. Wait for all calls.

        Returns:
            The results of fn, in the order of the nodes.

        Raises:
            TypeError: fn is not a function. Nothing runs.
            The first exception of fn, in the order of the nodes, after all calls end. It can be of any
            class. Its notes tell the other nodes that failed."""
        _values.function(fn, "fn")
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


@dataclasses.dataclass(frozen=True)
class SharedConnectionConfig:
    """The shared SSH connections of Nodes and Platform (share_connections=).

    With a SharedConnectionConfig, each node gets one local SSH master process. All the commands to the
    node go through it, so a command needs no new SSH login. close() stops the processes.

    do_preconnect: start the master process of each node in the constructor, for all nodes at the same
        time. Then the first command to a node is fast too. Default: False: a master process starts at the
        first command to its node. If SSH does not reach a node, the constructor does not fail: the first
        command to the node connects directly and reports the failure."""

    do_preconnect: bool = False

    def __post_init__(self) -> None:
        """Check the field. Raises TypeError if do_preconnect is not a bool."""
        if not isinstance(self.do_preconnect, bool):
            raise TypeError(f"do_preconnect must be a bool, not {type(self.do_preconnect).__name__}")


class Nodes:
    """The hosts of an Ansible inventory, over SSH.

        with ktest_api.Nodes("hosts.yaml", ssh_key="~/.ssh/id_ed25519") as hosts:
            hosts.get("worker-1").run("uname -r")

    inventory: an Ansible inventory file, INI or YAML. Default: $KTEST_INVENTORY. Its hosts are the
        nodes, with ansible_host (default: the host name), ansible_port, ansible_user,
        ansible_ssh_common_args and ansible_ssh_private_key_file. ansible-inventory reads it, so
        group_vars and host_vars apply. A host with ansible_connection=local is not a node.
    ssh_key: the private key for each node. Default: $KTEST_SSH_KEY, else the SSH agent and ~/.ssh/config.
    user: the SSH user for each node. It replaces ansible_user. Default: ansible_user, then the user
        that ssh selects (~/.ssh/config, then the local login name).
    ssh_options: ssh -o options, for example ["ProxyJump=bastion", "StrictHostKeyChecking=yes"].
        They replace the defaults. Without StrictHostKeyChecking or UserKnownHostsFile, ssh does not
        check the host keys and does not record them.
    project_dir: the directory of ansible-inventory. Default: the directory of the inventory.
    share_connections: a SharedConnectionConfig: keep one local SSH master process for each node, and
        send all commands to the node through it. A command then needs no new SSH login. close() stops
        the processes. Python calls close() at exit. Default: None. Each command opens its own SSH
        connection, unless ~/.ssh/config sets ControlMaster.
    k8s_nodes: the nodes of a cluster (Kubernetes.nodes()). Then a host that matches a Kubernetes node
        by name or address gets its Kubernetes name. The inventory name stays in node.inventory_name.
        Nodes keeps no link to the cluster: the Kubernetes calls are on Kubernetes.
    limits: the guards that the nodes enforce (ktest_api.Limits). Default: no limits.
        - read_only refuses the write actions: node.reboot(), node.replace_file(), node.restore_file() and
          the node.cri actions.
        - allowed_file_paths limits node.file(), node.has_file(), node.real_path(), node.pull(),
          node.sysctl(), node.conntrack(), node.dpkg.package_of() and node.systemd.boot_timeline(files=).
        - allowed_certificate_paths limits node.certificate().
        - max_seconds caps each node command, also node.run().
        The limits do not make node.run() or netns.run() safe: ktest-api cannot judge an arbitrary command.

    A node command runs as the SSH user. With sudo=True, it runs under sudo (not for the user root).

    __init__ tells the exceptions of the constructor."""

    def __init__(
        self,
        inventory: str | None = None,
        *,
        ssh_key: str | None = None,
        user: str | None = None,
        ssh_options: Sequence[str] = (),
        project_dir: str | None = None,
        k8s_nodes: "Sequence[K8sNode] | None" = None,
        share_connections: SharedConnectionConfig | None = None,
        limits: Limits | None = None,
    ) -> None:
        """Read the hosts of the inventory with ansible-inventory. It connects to no node, unless
        share_connections has do_preconnect=True. If SSH does not reach a node, a preconnect does not fail:
        the first command to the node reports the failure.

        Raises:
            InvalidValue: inventory is None and KTEST_INVENTORY is not set.
            NotFound: the inventory file does not exist.
            TypeError: share_connections is not a SharedConnectionConfig or None.
            AnsibleError: ansible-inventory is not found or fails.
            JSONError: the output of ansible-inventory has a wrong form or has no group "all".
            WaitTimeout: ansible-inventory does not end in 300 s.
            Error: share_connections cannot make its local directory, or the system has no /proc (not
                Linux)."""
        _values.optional_text(inventory, "inventory")
        _values.optional_text(ssh_key, "ssh_key")
        _values.optional_text(user, "user")
        opts = _values.texts(ssh_options, "ssh_options")
        _values.optional_filter(project_dir, "project_dir")
        if limits is not None:
            _values.instance(limits, Limits, "limits")
        if share_connections is not None and not isinstance(share_connections, SharedConnectionConfig):
            raise TypeError(
                f"share_connections must be a SharedConnectionConfig or None, not {type(share_connections).__name__}"
            )
        if k8s_nodes is not None and (not isinstance(k8s_nodes, Sequence) or isinstance(k8s_nodes, (str, bytes))):
            raise TypeError(f"k8s_nodes must be a sequence of K8sNode or None, not {type(k8s_nodes).__name__}")
        given = setting(inventory, "KTEST_INVENTORY")
        if given is None:
            raise InvalidValue("no inventory: pass inventory= or set KTEST_INVENTORY")
        _values.plain_text(given, "inventory")
        path = abs_path(given)
        if not os.path.exists(path):
            raise NotFound(f"no inventory at {given}")
        key = setting(ssh_key, "KTEST_SSH_KEY")
        if key is not None:
            _values.plain_text(key, "ssh_key")
        self.limits = limits or Limits()
        self._ssh = SSHClient(abs_path(key) if key else "", opts, self.limits.max_seconds)
        self._ansible = Ansible(path, project_dir=project_dir)
        self._inventory_data: dict[str, InventoryEntry] | None = None
        self._group_vars: dict[str, dict[str, Any]] | None = None
        self._lock = threading.Lock()
        discovered = None
        if k8s_nodes is not None:
            discovered = [inv.Discovered(k.name, k.internal_ip, list(k.addresses)) for k in k8s_nodes]
        specs = inv.inventory_nodes(path, "")
        self._nodes = sorted(
            (Node(inv.node(spec, user or "", discovered), self, self._ssh) for spec in specs), key=lambda n: n.name
        )
        self._sockets = ""
        if share_connections is not None:
            if not os.path.isdir("/proc"):
                raise Error("share_connections needs /proc to stop its SSH processes: it works on Linux only")
            try:
                self._sockets = tempfile.mkdtemp(prefix="ktest-api-")
            except OSError as e:
                raise Error(f"share_connections: cannot make a local directory: {e}") from e
            self._ssh.multiplex(self._sockets)
            atexit.register(self.close)
            if share_connections.do_preconnect:
                self._ssh.start_masters([n._spec for n in self._nodes])  # noqa: SLF001  # Nodes and Node are one unit

    def inventory_data(self) -> "dict[str, InventoryEntry]":
        """The hosts of the inventory with their groups and hostvars, by inventory name. ansible-inventory
        runs one time, at the first call.

        Returns:
            Each host by its inventory name.

        Raises:
            AnsibleError: ansible-inventory cannot read the inventory.
            JSONError: the output of ansible-inventory has a wrong form.
            WaitTimeout: ansible-inventory does not end in 300 s."""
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
        atexit.unregister(self.close)
        try:
            self._ssh.close_masters()
        finally:
            shutil.rmtree(self._sockets, ignore_errors=True)
            self._sockets = ""

    def __enter__(self) -> "Nodes":
        """Returns the Nodes. Raises nothing."""
        return self

    def __exit__(self, kind: type[BaseException] | None, value: BaseException | None, tb: TracebackType | None) -> None:
        """Call close(). Raises nothing."""
        self.close()

    def __iter__(self) -> Iterator[Node]:
        """Returns an iterator over the nodes, sorted by name. Raises nothing."""
        return iter(self._nodes)

    def __len__(self) -> int:
        """Returns the count of the nodes. Raises nothing."""
        return len(self._nodes)

    def __getitem__(self, index: int) -> Node:
        """Returns the node at the index, in the order of the names. Raises IndexError if there is no node
        at the index, as a list."""
        return self._nodes[index]

    def run(self, fn: Callable[[Node], T]) -> builtins.list[T]:
        """Call fn(node) on each node at the same time (see NodeGroup.run).

        Returns:
            The results of fn, in the order of the nodes.

        Raises:
            TypeError: fn is not a function. Nothing runs.
            The first exception of fn, in the order of the nodes (see NodeGroup.run)."""
        return NodeGroup(self._nodes).run(fn)

    def get(self, name: str) -> Node | None:
        """The node with this Kubernetes name, inventory name or address.

        Returns:
            The Node, or None if no node has the name or the address.

        Raises:
            TypeError: the name is not a str."""
        _values.text(name, "name")
        return next((n for n in self._nodes if name in (n.name, n.inventory_name, n.address)), None)

    def others(self, node: "Node | str") -> NodeGroup | None:
        """All nodes, except this one.

        Returns:
            The other nodes, as a NodeGroup, or None if no node has the name or the address (as get()).

        Raises:
            TypeError: the node is not a Node or a str."""
        this = self.get(name_of(node))
        if this is None:
            return None
        return NodeGroup(n for n in self._nodes if n is not this)

    def group_vars(self, name: str) -> dict[str, Any] | None:
        """The vars of the inventory group `name`, as group_vars/<name>.yml and the inventory set them. The
        vars of the hosts and of other groups are not merged in. "all" gives the vars for each host ({} if the
        inventory sets none).
        Templates are not rendered. node.inventory.hostvars gives the merged vars of one node.

        Returns:
            A copy of the vars, or None if the inventory has no group with that name.

        Raises:
            AnsibleError: ansible-inventory cannot read the inventory.
            JSONError: the output of ansible-inventory has a wrong form.
            WaitTimeout: ansible-inventory does not end in 300 s.
            TypeError: the name is not a str. Nothing runs."""
        _values.text(name, "name")
        with self._lock:
            if self._group_vars is None:
                self._group_vars = self._ansible.group_vars()
            found = self._group_vars
        return copy.deepcopy(found[name]) if name in found else None

    def group(self, name: str) -> NodeGroup | None:
        """The nodes in an inventory group, sorted by name. nodes.group("workers")[0] selects one node.
        As in Ansible, each host is in the group "all": group("all") gives each node.

        Returns:
            The nodes, as a NodeGroup, or None if the inventory has no group with that name (as group_vars()).
            The NodeGroup is empty if the group has no node.

        Raises:
            AnsibleError: ansible-inventory cannot read the inventory.
            JSONError: the output of ansible-inventory has a wrong form.
            WaitTimeout: ansible-inventory does not end in 300 s.
            TypeError: the name is not a str. Nothing runs."""
        if self.group_vars(name) is None:
            return None
        members = (n for n in self._nodes if name == "all" or name in n.inventory.groups)
        return NodeGroup(sorted(members, key=lambda n: n.name))


def _cni_config(node: str, path: str, text: str, raw: bool = False) -> CniConfig:
    """Returns the CniConfig of the text of one CNI configuration file. A .conflist file has "plugins": a list
    of objects. Another file is one plugin. Raises JSONError if the text is not a JSON object, a .conflist has
    no list of plugins, or a plugin has no type."""
    what = f"{node}: {path}"
    data = loads_dict(text, what)
    plugins = data.get("plugins") if path.endswith(".conflist") else [data]
    if not isinstance(plugins, list) or not plugins:
        raise JSONError(f"{what}: a .conflist file needs a list of plugins: {text[:200]!r}")
    types = [p.get("type") if isinstance(p, dict) else None for p in plugins]
    if not all(isinstance(t, str) and t for t in types):
        raise JSONError(f"{what}: a plugin has no type: {text[:200]!r}")
    return CniConfig(
        path=path,
        name=str(data.get("name") or ""),
        cni_version=str(data.get("cniVersion") or ""),
        plugins=[str(t) for t in types],
        raw=raw_data(raw, data),
    )
