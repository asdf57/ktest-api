"""The site: the nodes, how to reach them over SSH, the kubeconfig and Ansible. ktest-api reads
no site file. Platform() makes the site from its keywords. A program with its own file format
gives a mapping to parse(), or a Site to Platform(site=...)."""

import dataclasses
import json
import os
import subprocess
import sys
import types
import typing
from dataclasses import dataclass, field
from typing import Any, TypeVar

from .._current import KtestError

T = TypeVar("T")


class SiteError(KtestError):
    """The site is not valid, or a part of it cannot be read."""


# --- the site ------------------------------------------------------------------------


@dataclass
class SSH:
    user: str = ""
    port: int = 0
    identity: str = ""
    certificate: str = ""
    proxy_jump: str = ""
    known_hosts: str = ""
    strict_host_keys: bool = False  # True: check the SSH host keys against known_hosts
    become: str = ""
    connect_timeout: int = 0
    options: list[str] = field(default_factory=list)


@dataclass
class NodeSpec:
    name: str = ""
    address: str = ""
    user: str = ""
    port: int = 0
    options: list[str] = field(default_factory=list)  # the ssh -o options for this node only, after ssh.options


@dataclass
class AnsibleCfg:
    project_dir: str = ""
    inventory: str = ""
    playbook: str = ""


@dataclass
class Site:
    kubeconfig: str = ""
    kube_context: str = ""  # a context of the kubeconfig; default: its current-context
    ssh: SSH = field(default_factory=SSH)
    discover: bool | None = None
    nodes: list[NodeSpec] = field(default_factory=list)
    ansible: AnsibleCfg = field(default_factory=AnsibleCfg)
    path: str = field(default="", init=False)  # the path of the file, not a key in the file


_SCALARS: dict[Any, str] = {str: "a string", int: "an integer", bool: "true or false"}


def _value(value: Any, hint: Any, where: str) -> Any:
    """Returns the value, checked against the type hint of a field. A dataclass gets its values from a mapping.

    Raises SiteError if the value has the wrong type."""
    origin, args = typing.get_origin(hint), typing.get_args(hint)
    if hint is Any:
        return value
    if origin is types.UnionType:  # X | None. The caller already left out a null.
        return _value(value, args[0], where)
    if origin is list:
        if not isinstance(value, list):
            raise SiteError(f"{where}: want a list, got {value!r}")
        return [_value(v, args[0], f"{where}[{i}]") for i, v in enumerate(value)]
    if origin is dict:
        if not isinstance(value, dict):
            raise SiteError(f"{where}: want a mapping, got {value!r}")
        return {str(k): _value(v, args[1], f"{where}.{k}") for k, v in value.items()}
    if dataclasses.is_dataclass(hint):
        return fill(typing.cast("type", hint), value, where)
    if isinstance(value, hint) and (hint is bool or not isinstance(value, bool)):
        return value
    raise SiteError(f"{where}: want {_SCALARS[hint]}, got {value!r}")


def fill(cls: type[T], data: Any, where: str) -> T:
    """Returns a dataclass from a mapping.

    Raises SiteError for an unknown key or a value of the wrong type."""
    if not isinstance(data, dict):
        raise SiteError(f"{where or 'the top level'}: want a mapping, got {data!r}")
    hints = typing.get_type_hints(cls)
    keys = {f.name for f in dataclasses.fields(typing.cast("Any", cls)) if f.init}
    obj = cls()
    for key, value in data.items():
        name = f"{where}.{key}" if where else str(key)
        if key not in keys:
            raise SiteError(f"{name}: unknown key")
        if value is not None:
            setattr(obj, key, _value(value, hints[key], name))
    return obj


def parse(data: dict[str, Any], path: str = "") -> Site:
    """Returns the site in a mapping, with the defaults. path is the file that the mapping comes
    from. Relative paths are relative to its directory, or to the current directory when path is empty.

    Raises SiteError for an unknown key, a value of the wrong type, or a missing kubeconfig."""
    s = fill(Site, data, "")
    s.path = os.path.abspath(path) if path else ""
    _normalize(s, os.path.dirname(s.path) if path else os.getcwd())
    return s


def dump(s: Site) -> dict[str, Any]:
    """Returns the mapping of a site. parse(dump(s)) gives the same site. The paths in a parsed site
    are absolute."""
    data = dataclasses.asdict(s)
    del data["path"]
    return data


def _normalize(s: Site, base: str) -> None:
    if s.kubeconfig == "":
        s.kubeconfig = os.environ.get("KUBECONFIG", "")
    if s.kubeconfig == "":
        raise SiteError("kubeconfig is required")
    s.kubeconfig = resolve_path(base, s.kubeconfig)
    s.ssh.identity = resolve_path(base, s.ssh.identity)
    s.ssh.certificate = resolve_path(base, s.ssh.certificate)
    s.ssh.known_hosts = resolve_path(base, s.ssh.known_hosts)
    if s.ssh.connect_timeout == 0:
        s.ssh.connect_timeout = 10
    if s.ssh.become not in ("", "sudo"):
        raise SiteError('ssh.become: only "sudo" or empty is supported')
    if s.discover is None:
        s.discover = True
    seen: set[str] = set()
    for n in s.nodes:
        if n.name == "":
            raise SiteError("nodes: every entry needs a name")
        if n.name in seen:
            raise SiteError(f"nodes: {n.name} is listed twice")
        seen.add(n.name)
    s.ansible.project_dir = resolve_path(base, s.ansible.project_dir)
    s.ansible.inventory = resolve_path(base, s.ansible.inventory)
    if s.ansible.playbook == "":
        s.ansible.playbook = ansible_command("ansible-playbook")


def resolve_path(base: str, p: str) -> str:
    """Expand ~ and make relative paths relative to the base directory."""
    if p == "":
        return ""
    if p == "~" or p.startswith("~/"):
        home = os.path.expanduser("~")
        if home != "~":
            p = os.path.join(home, p[1:].lstrip("/")) if p != "~" else home
    if not os.path.isabs(p):
        p = os.path.join(base, p)
    return os.path.normpath(p)


# --- resolved nodes ---------------------------------------------------------------------------


@dataclass
class Node:
    """A resolved node: from the Kubernetes API, from the nodes of the site, or from both."""

    name: str
    address: str = ""
    user: str = ""
    port: int = 0
    options: list[str] = field(default_factory=list)
    in_cluster: bool = False
    inventory_name: str = ""  # the name of the entry in the site or the inventory, for example an IP address

    def to_json(self) -> dict[str, Any]:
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


@dataclass
class Discovered:
    name: str
    internal_ip: str = ""
    addresses: list[str] = field(default_factory=list)  # all status.addresses: InternalIP, ExternalIP, Hostname


def match(spec: NodeSpec, discovered: list[Discovered]) -> Discovered | None:
    """The Kubernetes node of a site entry. They match if the name or the address of the entry is the
    name or one of the addresses of the node (InternalIP, ExternalIP, Hostname). Thus an inventory that
    lists the nodes by IP address works."""
    keys = {spec.name, spec.address} - {""}
    return next((d for d in discovered if keys & {d.name, d.internal_ip, *d.addresses}), None)


def resolve(s: Site, discovered: list[Discovered]) -> tuple[list[Node], list[str]]:
    """Merge the discovered nodes with the nodes of the site. For each field, the site has priority.
    A node has the Kubernetes name if an entry matches a Kubernetes node (see match). The name of the
    entry stays in inventory_name.

    Raises SiteError if a node has no address."""
    warnings: list[str] = []
    by_name: dict[str, Node] = {}
    if s.discover:
        for d in discovered:
            by_name[d.name] = Node(name=d.name, address=d.internal_ip, in_cluster=True)
    for spec in s.nodes:
        d = match(spec, discovered)
        name = d.name if d else spec.name
        n = by_name.get(name)
        if n is None:
            n = Node(name=name, address=d.internal_ip if d else "", in_cluster=d is not None)
            if s.discover:
                warnings.append(f"node {spec.name} is in the nodes of the site but not in the cluster")
        if spec.address:
            n.address = spec.address
        elif not n.address:
            n.address = spec.name  # as in Ansible: with no ansible_host, SSH connects to the host name
        n.inventory_name = spec.name
        n.user = spec.user
        n.port = spec.port
        n.options = spec.options
        by_name[name] = n
    nodes: list[Node] = []
    for n in sorted(by_name.values(), key=lambda n: n.name):
        if n.address == "":
            raise SiteError(f"node {n.name} has no address: give its address (NodeSpec address)")
        if n.user == "":
            n.user = s.ssh.user
        if n.port == 0:
            n.port = s.ssh.port
        nodes.append(n)
    return nodes, warnings


# --- Ansible inventory groups ------------------------------------------------------------------


def group_hosts(inv: dict[str, Any], group: str, seen: set[str]) -> list[str]:
    """The hosts of a group and of its child groups, from the output of `ansible-inventory --list`.

    Raises SiteError if the group is not in the inventory."""
    if group in seen:
        return []
    seen.add(group)
    if group not in inv:
        raise SiteError(f'inventory has no group "{group}"')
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
    returns the command on PATH."""
    local = os.path.join(os.path.dirname(sys.executable), name)
    return local if os.access(local, os.X_OK) else name


def list_inventory(inventory: str, binary: str = "", cwd: str | None = None, export: bool = False) -> dict[str, Any]:
    """The output of `ansible-inventory --list`: the groups (hosts, children) and _meta.hostvars.
    ansible-inventory reads each inventory format of Ansible (INI, YAML, group_vars, host_vars).

    With export=True, the command also gets --export. Then each group has its own "vars", and the
    hostvars contain only the vars of the host itself. Ansible does not merge them.

    Raises SiteError if ansible-inventory is not found, fails, or gives output that is not JSON."""
    binary = binary or ansible_command("ansible-inventory")
    try:
        proc = subprocess.run(
            [binary, "-i", inventory, "--list", *(["--export"] if export else [])],
            capture_output=True,
            check=False,
            cwd=cwd,
            timeout=300,
        )
    except FileNotFoundError:
        raise SiteError(f"{binary} not found") from None
    except subprocess.TimeoutExpired:
        raise SiteError(f"{binary}: no answer in 300 s") from None
    if proc.returncode != 0:
        raise SiteError("ansible-inventory: " + proc.stderr.decode(errors="replace").strip())
    try:
        return json.loads(proc.stdout)
    except ValueError as e:
        raise SiteError(f"ansible-inventory --list: {e}") from None


def inventory_nodes(inventory: str, group: str) -> list[NodeSpec]:
    """The hosts of a group in an Ansible inventory. A host with `ansible_connection: local` (for
    example localhost) is not a node: Ansible runs its tasks on the control host, not by SSH."""
    inv = list_inventory(inventory)
    hostvars = (inv.get("_meta") or {}).get("hostvars") or {}
    hosts = sorted(set(group_hosts(inv, group or "all", set())))
    nodes = []
    for h in hosts:
        v = hostvars.get(h) or {}
        if v.get("ansible_connection") == "local":
            continue
        n = NodeSpec(name=h)
        if isinstance(v.get("ansible_host"), str):
            n.address = v["ansible_host"]
        if isinstance(v.get("ansible_user"), str):
            n.user = v["ansible_user"]
        if isinstance(v.get("ansible_port"), (int, float)) and not isinstance(v.get("ansible_port"), bool):
            n.port = int(v["ansible_port"])
        if isinstance(v.get("ansible_ssh_common_args"), str):
            n.options = ssh_options(v["ansible_ssh_common_args"])
        key = v.get("ansible_ssh_private_key_file")
        if isinstance(key, str) and key:
            n.options.append("IdentityFile=" + _expand_home(key))
        nodes.append(n)
    return nodes


def ssh_options(args: str) -> list[str]:
    """Returns the -o options of an ssh argument string (ansible_ssh_common_args). For example,
    "-o HostKeyAlias=x -oUser=y" gives [HostKeyAlias=x, User=y]."""
    out: list[str] = []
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
    """Returns the path with a leading ~/ changed to the home directory."""
    home = os.path.expanduser("~")
    return os.path.join(home, p[2:]) if p.startswith("~/") and home != "~" else p
