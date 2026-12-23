"""The nodes of an Ansible inventory, and their match with the nodes of a Kubernetes cluster."""

import contextlib
import json
import os
import shlex
import sys
import tempfile
from collections.abc import Generator
from dataclasses import dataclass, field
from typing import Any

from ._proc import Deadline, run_command
from ._util import output_state
from .errors import AnsibleError, JSONError, WaitTimeout
from .result import WaitResult


@dataclass(frozen=True)
class NodeSpec:
    """A host of the inventory."""

    name: str = ""
    address: str = ""
    user: str = ""
    port: int = 0
    options: list[str] = field(default_factory=list)  # the ssh -o options of this host (ansible_ssh_common_args)


@dataclass(frozen=True)
class Node:
    """A node: a host of the inventory, with its Kubernetes name if it is in the cluster."""

    name: str
    address: str = ""
    user: str = ""
    port: int = 0
    options: list[str] = field(default_factory=list)
    in_cluster: bool = False
    inventory_name: str = ""  # the name of the host in the inventory, for example an IP address

    def to_json(self) -> dict[str, Any]:
        """Returns the node as a JSON object, without its empty fields. Raises nothing."""
        out: dict[str, Any] = {"name": self.name, "address": self.address}
        if self.inventory_name and self.inventory_name != self.name:
            out["inventory_name"] = self.inventory_name
        if self.user:
            out["user"] = self.user
        if self.port:
            out["port"] = self.port
        if self.options:
            out["options"] = self.options
        out["in_cluster"] = self.in_cluster
        return out


@dataclass(frozen=True)
class Discovered:
    """A node of the Kubernetes cluster, with its addresses."""

    name: str
    internal_ip: str = ""
    addresses: list[str] = field(default_factory=list)  # all status.addresses: InternalIP, ExternalIP, Hostname


def match(spec: NodeSpec, discovered: list[Discovered]) -> Discovered | None:
    """The Kubernetes node of an inventory host. They match if the name or the address of the host is the
    name or one of the addresses of the node (InternalIP, ExternalIP, Hostname). Thus an inventory that
    lists the nodes by IP address works. Returns the first node that matches, or None if no node
    matches. Raises nothing."""
    keys = {spec.name, spec.address} - {""}
    return next((d for d in discovered if keys & {d.name, d.internal_ip, *d.addresses}), None)


def node(spec: NodeSpec, user: str, discovered: list[Discovered] | None) -> Node:
    """The node of an inventory host. user replaces ansible_user if it is given. With the nodes of the
    cluster (discovered), a host that matches a Kubernetes node (see match) gets the Kubernetes name.
    Its inventory name stays in inventory_name. Without ansible_host, the address is the host name, as
    in Ansible. Returns the Node. Raises nothing."""
    d = match(spec, discovered) if discovered is not None else None
    return Node(
        name=d.name if d else spec.name,
        address=spec.address or spec.name,
        user=user or spec.user,
        port=spec.port,
        options=list(spec.options),
        in_cluster=d is not None,
        inventory_name=spec.name,
    )


# --- Ansible inventory groups ------------------------------------------------------------------


def group_hosts(inv: dict[str, Any], group: str, seen: set[str]) -> list[str]:
    """Returns the hosts of a group and of its child groups, from the output of `ansible-inventory --list`.
    A group in `seen` gives [], and a child group that is not in the output adds nothing.

    Raises JSONError if the group is not in the inventory."""
    if group in seen:
        return []
    seen.add(group)
    if group not in inv:
        raise JSONError(f'inventory has no group "{group}"')
    g: dict[str, Any] = inv[group] or {}
    hosts: list[str] = [str(h) for h in g.get("hosts") or []]
    for child in g.get("children") or []:
        if child not in inv:
            continue  # listed but empty: ansible-inventory leaves out an empty group such as "ungrouped"
        hosts.extend(group_hosts(inv, child, seen))
    return hosts


def ansible_command(name: str) -> str:
    """Returns an Ansible command of the ansible-core that ktest-api installs, next to this Python.
    A tool install (uv tool, pipx) does not put that directory on PATH. If the command is not there,
    returns the command on PATH. Raises nothing."""
    local = os.path.join(os.path.dirname(sys.executable), name)
    return local if os.access(local, os.X_OK) else name


@contextlib.contextmanager
def ansible_env(base: dict[str, str] | None = None) -> Generator[dict[str, str]]:
    """Return an environment for an Ansible command, with a temporary ANSIBLE_LOCAL_TEMP if it is not set.
    Without it, Ansible tries to create ~/.ansible/tmp and fails when $HOME is read-only. Raises OSError if
    Python cannot make a temporary directory."""
    env = dict(os.environ if base is None else base)
    if "ANSIBLE_LOCAL_TEMP" in env:
        yield env
        return
    with tempfile.TemporaryDirectory(prefix="ktest-ansible-") as tmp:
        env["ANSIBLE_LOCAL_TEMP"] = tmp
        yield env


def list_inventory(inventory: str, binary: str = "", cwd: str | None = None, export: bool = False) -> dict[str, Any]:
    """Returns the output of `ansible-inventory --list`: the groups (hosts, children) and _meta.hostvars.
    ansible-inventory reads each inventory format of Ansible (INI, YAML, group_vars, host_vars).

    With export=True, the command also gets --export. Then each group has its own "vars", and the
    hostvars contain only the vars of the host itself. Ansible does not merge them.

    Raises AnsibleError if ansible-inventory is not found or fails, WaitTimeout if it does not end in
    300 s, and JSONError if its output is not a JSON object of groups and _meta.hostvars."""
    binary = binary or ansible_command("ansible-inventory")
    try:
        with ansible_env() as env:
            done = run_command(
                Deadline(300),
                [binary, "-i", inventory, "--list", *(["--export"] if export else [])],
                cwd=cwd,
                env=env,
            )
    except OSError as e:
        raise AnsibleError(f"{binary}: {e}") from e
    if done.killed:
        state = output_state(done.stdout, done.stderr)
        raise WaitTimeout(f"the end of {binary} -i {inventory}", WaitResult(False, done.duration, state))
    if done.rc != 0:
        cause = done.stderr.decode(errors="replace").strip() or f"exit code {done.rc}"
        raise AnsibleError(f"ansible-inventory -i {inventory}: {cause}")
    try:
        found = json.loads(done.stdout)
    except ValueError as e:
        raise JSONError(f"ansible-inventory --list: the output is not JSON: {e}") from e
    if not isinstance(found, dict) or not _well_formed(found):
        raise JSONError("ansible-inventory --list: the output is not a JSON object of groups and _meta.hostvars")
    return found


def _well_formed(listing: dict[str, Any]) -> bool:
    """Returns True if the output of ansible-inventory has the form that the parsers read: each group is
    an object or null with lists of str hosts and children and an object of vars, and _meta.hostvars is an
    object of objects. ansible-inventory always writes _meta: an output without it has a wrong form. Raises
    nothing."""
    meta = listing.get("_meta")
    if not isinstance(meta, dict):
        return False
    hostvars = meta.get("hostvars")
    if hostvars is None:
        hostvars = {}
    if not isinstance(hostvars, dict) or not all(v is None or isinstance(v, dict) for v in hostvars.values()):
        return False
    for name, group in listing.items():
        if name == "_meta" or group is None:
            continue
        if not isinstance(group, dict):
            return False
        gvars = group.get("vars")
        if gvars is not None and not isinstance(gvars, dict):
            return False
        for key in ("hosts", "children"):
            entries = group.get(key)
            if entries is not None and (not isinstance(entries, list) or not all(isinstance(x, str) for x in entries)):
                return False
    return True


def inventory_nodes(inventory: str, group: str) -> list[NodeSpec]:
    """The hosts of a group in an Ansible inventory. A host with `ansible_connection: local` (for
    example localhost) is not a node: Ansible runs its tasks on the control host, not by SSH. "" is the
    group "all".

    Returns the hosts, sorted by name. Raises AnsibleError if ansible-inventory is not found or fails,
    WaitTimeout if it does not end in 300 s, and JSONError if its output is not a JSON object or does not
    have the group."""
    inv = list_inventory(inventory)
    hostvars = (inv.get("_meta") or {}).get("hostvars") or {}
    hosts = sorted(set(group_hosts(inv, group or "all", set())))
    nodes = []
    for h in hosts:
        v = hostvars.get(h) or {}
        if v.get("ansible_connection") == "local":
            continue
        host, user, port, args = (
            v.get("ansible_host"),
            v.get("ansible_user"),
            v.get("ansible_port"),
            v.get("ansible_ssh_common_args"),
        )
        options = ssh_options(args) if isinstance(args, str) else []
        key = v.get("ansible_ssh_private_key_file")
        if isinstance(key, str) and key:
            options.append("IdentityFile=" + _expand_home(key))
        nodes.append(
            NodeSpec(
                name=h,
                address=host if isinstance(host, str) else "",
                user=user if isinstance(user, str) else "",
                port=int(port) if isinstance(port, (int, float)) and not isinstance(port, bool) else 0,
                options=options,
            )
        )
    return nodes


def ssh_options(args: str) -> list[str]:
    """Returns the -o options of an ssh argument string (ansible_ssh_common_args). For example,
    "-o HostKeyAlias=x -oUser=y" gives [HostKeyAlias=x, User=y]. It skips the other arguments. Raises
    nothing."""
    out: list[str] = []
    try:
        fields = shlex.split(args)
    except ValueError:
        fields = args.split()
    i = 0
    while i < len(fields):
        f = fields[i]
        if f == "-o" and i + 1 < len(fields):
            i += 1
            out.append(fields[i].strip("\"'"))
        elif f.startswith("-o") and len(f) > 2:
            out.append(f[2:].strip("\"'"))
        i += 1
    return out


def _expand_home(p: str) -> str:
    """Returns the path with a leading ~/ changed to the home directory. Raises nothing."""
    home = os.path.expanduser("~")
    return os.path.join(home, p[2:]) if p.startswith("~/") and home != "~" else p
