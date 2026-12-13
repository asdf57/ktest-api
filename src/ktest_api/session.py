"""A session: the nodes and the cluster of a site, from your own Python program.

    import ktest_api

    with ktest_api.connect(inventory="hosts.yaml", ssh_key="~/.ssh/id_ed25519") as p:
        p.node("worker-1").run("uname -r").stdout
        p.k8s.apply({...})                  # the session writes an undo to the journal
    # Here the session has undone the changes.

Without `with`, call close(), or the session closes when Python exits. The state of a session (the
undo journal and the site) is in a temporary directory, and close() removes it. If the undo is
incomplete, or the process stops before close(), `ktest-api recover <that directory>` runs the
undo entries that are left."""

import atexit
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
from .engine.site import Site, SiteError, dump, inventory_nodes, parse

STATE = "session.json"  # in the state directory: the site and the directory of the session, for recover()


class Config(TypedDict, total=False):
    """What connect() takes. A site has three items (the kubeconfig, the inventory and the SSH key)
    and an optional SSH user.

    kubeconfig: the cluster. Default: $KUBECONFIG, then ~/.kube/config.
    inventory: an Ansible inventory file, INI or YAML (required). Its hosts are the nodes, with
        ansible_host (default: the host name), ansible_port, ansible_user, ansible_ssh_common_args
        and ansible_ssh_private_key_file. ansible-inventory reads it, so group_vars and host_vars
        apply. It is also the inventory of session.ansible.play. The play paths are relative to its
        directory. The cluster does not add nodes. It only tells which nodes are in it.
    ssh_key: the private key for each node. Default: the SSH agent and ~/.ssh/config.
    user: the SSH user for each node. It replaces ansible_user. Default: ansible_user, then the
        user that ssh selects (~/.ssh/config, then the local login name).
    site: a complete Site, for a program with its own site file (see engine.site.parse). It
        replaces the other site keywords.
    yes: do not ask on the terminal before a reboot.
    out: where the log goes, for example sys.stderr. Default: nowhere. A session prints nothing.

    Node commands run under sudo, except on a node with the user root. ktest-api does not check
    the SSH host keys and does not record them.
    """

    kubeconfig: str
    inventory: str
    ssh_key: str
    user: str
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
        self.left = -1  # the number of undo entries that are left after close()
        super().__init__()
        atexit.register(self.close)

    def close(self) -> int:
        """Undo the changes (newest first). Return the number of undo entries that are left. A
        second close() does nothing."""
        if self.left >= 0:
            return self.left
        try:
            self.left = self._engine.undo_all(background().with_timeout(30 * 60))
        finally:
            self._engine.close()
            attach(None)
            Session._open = None
        if self.left:
            sys.stderr.write(f"ktest-api: the undo is incomplete. Run `ktest-api recover {self.state}`\n")
        else:
            shutil.rmtree(self.state, ignore_errors=True)
        return self.left

    def __enter__(self) -> "Session":
        return self

    def __exit__(self, kind: type[BaseException] | None, value: BaseException | None, tb: TracebackType | None) -> None:
        self.close()


def connect(config: Config | None = None, /, **options: Unpack[Config]) -> Session:
    """Open a session. Give a config dict (see Config), keyword arguments, or both.

    Raises SiteError if the kubeconfig or the inventory is missing or not valid. Raises TypeError for
    an unknown keyword. Raises RuntimeError if a session is already open in this process."""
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
    cwd = os.path.dirname(site.path) if site.path else os.getcwd()  # the directory of shell()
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
    """Run the undo entries that a session left in its state directory. Return the number of entries
    that are still left. If no entry is left, remove the directory."""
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
    """Returns the site of a config, with the defaults and the checks of parse()."""
    given = cfg.get("site")
    return parse(dump(given), given.path) if given else parse(_site_data(cfg))


def _site_data(cfg: Config) -> dict[str, JSONValue]:
    """Returns the mapping of the site from the items in the config."""
    kubeconfig = cfg.get("kubeconfig") or os.environ.get("KUBECONFIG") or ""
    if not kubeconfig and os.path.exists(os.path.expanduser("~/.kube/config")):
        kubeconfig = "~/.kube/config"
    if not kubeconfig:
        raise SiteError("no kubeconfig: pass kubeconfig or set KUBECONFIG")

    def path(p: str) -> str:
        return os.path.abspath(os.path.expanduser(p))

    ssh: dict[str, JSONValue] = {"become": "sudo"}
    if cfg.get("ssh_key"):
        ssh["identity"] = path(cfg["ssh_key"])
    inventory = cfg.get("inventory")
    if not inventory:
        raise SiteError("connect: inventory is required: the nodes come from the Ansible inventory")
    nodes: list[JSONValue] = []
    for n in inventory_nodes(path(inventory), ""):
        # Without ansible_host, the address is the inventory host name, as for Ansible.
        node: dict[str, JSONValue] = {"name": n.name, "address": n.address or n.name, "options": list(n.options)}
        user = cfg.get("user") or n.user
        if user:
            node["user"] = user
        if n.port:
            node["port"] = n.port
        nodes.append(node)
    data: dict[str, JSONValue] = {"kubeconfig": path(kubeconfig), "ssh": ssh, "discover": False, "nodes": nodes}
    data["ansible"] = {"project_dir": os.path.dirname(path(inventory)), "inventory": path(inventory)}
    return data
