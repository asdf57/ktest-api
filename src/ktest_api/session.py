"""A session: the nodes and the cluster of a site, from your own Python program.

    import ktest_api

    with ktest_api.connect(inventory="hosts.yaml", ssh_key="~/.ssh/id_ed25519") as p:
        p.node("worker-1").run("uname -r").stdout
        pod = p.k8s.apply({...})            # a Handle with the old state
        pod.undo()                          # only if you want the old state back

A session records nothing and undoes nothing by itself. close() stops the local SSH master
processes; it changes nothing on the site. Without `with`, call close(), or the session closes
when Python exits."""

import atexit
import io
import os
import shutil
import tempfile
import threading
import time
from collections.abc import Callable
from types import TracebackType
from typing import TextIO, TypedDict, Unpack

from ._api import Platform
from ._current import attach, cancel, interrupt
from ._json import JSONValue
from .engine.engine import Engine, load_env
from .engine.proc import background
from .engine.site import Site, SiteError, dump, inventory_nodes, parse


class Config(TypedDict, total=False):
    """What connect() takes. A site has three items (the kubeconfig, the inventory and the SSH key)
    and an optional SSH user.

    kubeconfig: the cluster. Default: $KUBECONFIG, then ~/.kube/config.
    context: the context of the kubeconfig to use. Default: its current-context.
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
    out: where the log goes, for example sys.stderr. Default: nowhere. A session prints nothing.

    A node command runs as the SSH user. With sudo=True, it runs under sudo (not needed for the user
    root). ktest-api does not check the SSH host keys and does not record them.
    """

    kubeconfig: str
    context: str
    inventory: str
    ssh_key: str
    user: str
    site: Site
    out: TextIO


_lock = threading.Lock()


class Session(Platform):
    """A connection to a cluster and its nodes, with the engine in this process. Open it with
    connect()."""

    _open: "Session | None" = None  # the open session of this process

    def __init__(self, cfg: Config) -> None:
        unknown = sorted(set(cfg) - set(Config.__annotations__))
        if unknown:
            raise TypeError(f"connect: unknown config keys {unknown} (known: {sorted(Config.__annotations__)})")
        with _lock:
            if Session._open is not None:
                raise RuntimeError("a session is already open in this process: close() it first")
            self._sockets = tempfile.mkdtemp(prefix="ktest-api-")  # the sockets of the SSH masters
            try:
                self._engine = _start(cfg, self._sockets)
            except BaseException:
                shutil.rmtree(self._sockets, ignore_errors=True)
                raise
            attach(self._engine)
            Session._open = self
        self._closed = False
        super().__init__()
        atexit.register(self.close)

    def close(self) -> None:
        """Stop the local SSH master processes. It changes nothing on the site. A second close() does
        nothing."""
        if self._closed:
            return
        self._closed = True
        try:
            self._engine.close()
        finally:
            attach(None)
            Session._open = None
            shutil.rmtree(self._sockets, ignore_errors=True)

    def interrupt(self) -> None:
        """Stop gracefully: the running call finishes, then raises Cancelled one time. Later calls
        work. Call it from your own signal handler (ktest-api installs none)."""
        interrupt()

    def cancel(self) -> None:
        """Stop at once: the running call ends and raises Cancelled. Each later call raises Cancelled."""
        cancel()

    def __enter__(self) -> "Session":
        return self

    def __exit__(self, kind: type[BaseException] | None, value: BaseException | None, tb: TracebackType | None) -> None:
        self.close()


def connect(config: Config | None = None, /, **options: Unpack[Config]) -> Session:
    """Open a session. Give a config dict (see Config), keyword arguments, or both.

    Raises SiteError if the kubeconfig or the inventory is missing or not valid. Raises TypeError for
    an unknown keyword. Raises RuntimeError if a session is already open in this process."""
    return Session({**(config or {}), **options})


def _write_line(out: TextIO, text: str) -> None:
    """Write one log line with the time to `out`."""
    out.write(f"{time.strftime('%H:%M:%S')} {text.rstrip()}\n")
    out.flush()


def _log(out: TextIO | None) -> Callable[[str], None] | None:
    """The log function of the engine: a line with the time to `out`, or None if out is None."""
    return (lambda text: _write_line(out, text)) if out is not None else None


def _path(p: str) -> str:
    """The absolute path, with ~ expanded."""
    return os.path.abspath(os.path.expanduser(p))


def _start(cfg: Config, sockets: str) -> Engine:
    """Load the site, open the engine, and connect to the nodes. sockets: a directory for the sockets
    of the SSH masters."""
    site = make_site(cfg)
    warnings = io.StringIO()
    env = load_env(background(), site, warnings)
    e = Engine(env.site, env.kube, env.ssh, env.nodes, log=_log(cfg.get("out")))
    e.cwd = os.path.dirname(site.path) if site.path else os.getcwd()  # the directory of shell()
    for w in warnings.getvalue().splitlines():
        e.log(w)
    e.open(sockets)
    return e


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

    ssh: dict[str, JSONValue] = {"become": "sudo"}
    if cfg.get("ssh_key"):
        ssh["identity"] = _path(cfg["ssh_key"])
    inventory = cfg.get("inventory")
    if not inventory:
        raise SiteError("connect: inventory is required: the nodes come from the Ansible inventory")
    nodes: list[JSONValue] = []
    for n in inventory_nodes(_path(inventory), ""):
        # Without ansible_host, the address is the inventory host name, as for Ansible.
        node: dict[str, JSONValue] = {"name": n.name, "address": n.address or n.name, "options": list(n.options)}
        user = cfg.get("user") or n.user
        if user:
            node["user"] = user
        if n.port:
            node["port"] = n.port
        nodes.append(node)
    data: dict[str, JSONValue] = {"kubeconfig": _path(kubeconfig), "ssh": ssh, "discover": False, "nodes": nodes}
    if cfg.get("context"):
        data["kube_context"] = cfg["context"]
    data["ansible"] = {"project_dir": os.path.dirname(_path(inventory)), "inventory": _path(inventory)}
    return data
