"""A session: the nodes and the cluster of a site, from your own Python program.

    import ktest_api

    with ktest_api.connect(inventory="hosts.yaml", ssh_key="~/.ssh/id_ed25519") as p:
        p.node("worker-1").run("uname -r").stdout
        p.k8s.apply({...})                  # the session journals an undo
    # here the session has undone the changes

Without `with`, call close(), or the session closes when Python exits. The state of a session (the
undo journal and the site) is in a temporary directory, and close() removes it. If the cleanup is
incomplete, or the process stops before close(), `ktest-api recover <that directory>` runs the
undo entries that are left."""

import atexit
import dataclasses
import io
import json
import os
import secrets
import shutil
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from types import TracebackType
from typing import TextIO, TypedDict, Unpack

from ._api import Platform
from ._current import attach
from ._json import JSONValue
from .engine.engine import Engine, ask_on_terminal, load_env
from .engine.proc import background
from .engine.site import NodeSpec, Site, SiteError, dump, inventory_nodes, parse

STATE = "session.json"  # in the state directory: the site and the directory of the session, for recover


class Config(TypedDict, total=False):
    """What connect() takes (every key optional): the pieces of a site, or a complete `site`.

    nodes: the nodes, with their addresses: [NodeSpec("w1", address="10.0.0.11", port=22)]. With
        an inventory too, an entry here changes the inventory entry of the same name.

    inventory: an Ansible inventory; its hosts (or those of `group`) are the nodes, with their
        ansible_host/ansible_user/ansible_port (without ansible_host, the name is the address, as
        Ansible does), ansible_ssh_common_args (-o options such as HostKeyAlias) and
        ansible_ssh_private_key_file, groups and vars (node.groups, node.hostvars); also the
        inventory for session.ansible.play. Without an inventory and nodes, the nodes come from
        the cluster.
    ansible_dir: the Ansible project dir: session.ansible.play("plays/x.yml") paths are relative to it and
        ansible-playbook runs there (default: the inventory's directory).
    kubeconfig: default $KUBECONFIG, then ~/.kube/config.
    ssh_key: the private key for every node, or {node name: key} for a key per node.
    ssh_user: the SSH user (default: the inventory's, then ssh's own config).
    known_hosts, strict_host_keys: host key checking (default: no check); True checks the keys.
    sudo: node commands under sudo (default: unless ssh_user is root).
    site: a complete Site, for the settings that have no keyword here (proxy_jump, certificate...).
        A program with its own file format makes it with engine.site.parse().
    yes: do not ask on the terminal before reboots.
    out: where the log goes, e.g. sys.stderr (default: nowhere; a session prints nothing).
    """

    inventory: str
    group: str
    ansible_dir: str
    kubeconfig: str
    ssh_key: str | dict[str, str]
    ssh_user: str
    known_hosts: str
    strict_host_keys: bool
    sudo: bool
    nodes: list[NodeSpec]
    site: Site
    yes: bool
    out: TextIO


_lock = threading.Lock()


class Session(Platform):
    """A connection to a cluster and its nodes, with the engine in this process. close() undoes
    the changes. Open it with connect()."""

    _open: "Session | None" = None  # the open session of this process

    def __init__(self, cfg: Config) -> None:
        unknown = sorted(set(cfg) - set(Config.__annotations__))
        if unknown:
            raise TypeError(f"connect: unknown config keys {unknown} (known: {sorted(Config.__annotations__)})")
        with _lock:
            if Session._open is not None:
                raise RuntimeError("a session is already open in this process: close() it first")
            self.state = tempfile.mkdtemp(prefix="ktest-api-")
            try:
                self._engine = _start(cfg, self.state)
            except BaseException:
                shutil.rmtree(self.state, ignore_errors=True)
                raise
            attach(self._engine)
            Session._open = self
        self.left = -1  # the undo entries that are left, after close()
        super().__init__()
        atexit.register(self.close)

    def close(self) -> int:
        """Undo the changes (newest first). Return the number of undo entries that are left. A
        second close does nothing."""
        if self.left >= 0:
            return self.left
        try:
            self.left = self._engine.undo_all(background().with_timeout(30 * 60))
        finally:
            self._engine.close()
            attach(None)
            Session._open = None
        if self.left:
            sys.stderr.write(f"ktest-api: cleanup incomplete; run `ktest-api recover {self.state}`\n")
        else:
            shutil.rmtree(self.state, ignore_errors=True)
        return self.left

    def __enter__(self) -> "Session":
        return self

    def __exit__(self, kind: type[BaseException] | None, value: BaseException | None, tb: TracebackType | None) -> None:
        self.close()


def connect(config: Config | None = None, /, **options: Unpack[Config]) -> Session:
    """Open a session. Give a config dict (see Config) and/or keyword arguments."""
    return Session({**(config or {}), **options})


def _writer(out: TextIO | None) -> Callable[[str], None] | None:
    if out is None:
        return None

    def line(text: str) -> None:
        out.write(f"{time.strftime('%H:%M:%S')} {text.rstrip()}\n")
        out.flush()

    return line


def _start(cfg: Config, state: str) -> Engine:
    """Load the site, open the engine with its journal in the state directory, and connect to the nodes."""
    site = make_site(cfg)
    cwd = os.path.dirname(site.path) if site.path else os.getcwd()  # where shell() runs
    with open(os.path.join(state, STATE), "w", encoding="utf-8") as f:
        json.dump({"site": dump(site), "cwd": cwd}, f)
    warnings = io.StringIO()
    env = load_env(background(), site, warnings)
    log = _writer(cfg.get("out"))
    label = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + "-" + secrets.token_hex(2)
    e = Engine(env.site,
               env.kube,
               env.ssh,
               env.nodes,
               os.path.join(state, "undo.jsonl"),
               label,
               log=log,
               confirm=None if cfg.get("yes") else ask_on_terminal())
    e.cwd = cwd
    for w in warnings.getvalue().splitlines():
        e.log(w)
    control = os.path.join(state, "ssh")
    os.mkdir(control)
    e.open(control)
    return e


def recover(state: str, out: TextIO = sys.stderr) -> int:
    """Run the undo entries that a session left in its state directory. Return the number that are
    still left. With none left, remove the directory."""
    with open(os.path.join(state, STATE), encoding="utf-8") as f:
        saved = json.load(f)
    cwd = str(saved["cwd"])
    env = load_env(background(), parse(saved["site"]), out)
    e = Engine(env.site, env.kube, env.ssh, env.nodes, os.path.join(state, "undo.jsonl"), "", log=_writer(out))
    e.cwd = cwd
    left = e.undo_all(background().with_timeout(30 * 60))
    if not left:
        shutil.rmtree(state, ignore_errors=True)
    return left


def make_site(cfg: Config) -> Site:
    """The site of a config, with the defaults and the checks of parse()."""
    given = cfg.get("site")
    return parse(dump(given), given.path) if given else parse(_site_data(cfg))


def _site_data(cfg: Config) -> dict[str, JSONValue]:
    """The mapping of the site from the pieces in the config."""
    kubeconfig = cfg.get("kubeconfig") or os.environ.get("KUBECONFIG") or ""
    if not kubeconfig and os.path.exists(os.path.expanduser("~/.kube/config")):
        kubeconfig = "~/.kube/config"
    if not kubeconfig:
        raise SiteError("no kubeconfig: pass kubeconfig or set KUBECONFIG")

    def path(p: str) -> str:
        return os.path.abspath(os.path.expanduser(p))

    user = cfg.get("ssh_user", "")
    sudo = cfg.get("sudo", user != "root")
    ssh: dict[str, JSONValue] = {"become": "sudo" if sudo else ""}
    if user:
        ssh["user"] = user
    key = cfg.get("ssh_key")
    if isinstance(key, str):
        ssh["identity"] = path(key)
    if "known_hosts" in cfg:
        ssh["known_hosts"] = path(cfg["known_hosts"])
    if cfg.get("strict_host_keys"):
        ssh["strict_host_keys"] = True
    data: dict[str, JSONValue] = {"kubeconfig": path(kubeconfig), "ssh": ssh, "discover": True}
    nodes: dict[str, dict[str, JSONValue]] = {}
    inventory = cfg.get("inventory")
    if inventory:
        for n in inventory_nodes(path(inventory), cfg.get("group", "")):
            # Without ansible_host, the address is the inventory name, as Ansible connects.
            node: dict[str, JSONValue] = {"name": n.name, "address": n.address or n.name}
            if n.user:
                node["user"] = n.user
            if n.port:
                node["port"] = n.port
            if n.options:
                node["options"] = list(n.options)
            nodes[n.name] = node
        data["discover"] = False  # the inventory says which nodes; the cluster still says which are in it
        project = path(cfg["ansible_dir"]) if "ansible_dir" in cfg else os.path.dirname(path(inventory))
        data["ansible"] = {"project_dir": project, "inventory": path(inventory)}
    for spec in cfg.get("nodes", []):
        node = nodes.setdefault(spec.name, {"name": spec.name})
        node.update({k: v for k, v in dataclasses.asdict(spec).items() if v})
        data["discover"] = False  # only the listed nodes
    if isinstance(key, dict):
        for name, k in key.items():
            node = nodes.setdefault(name, {"name": name})
            options = node.get("options")
            node["options"] = [*(options if isinstance(options, list) else []), "IdentityFile=" + path(k)]
    if nodes:
        data["nodes"] = list(nodes.values())
    return data
