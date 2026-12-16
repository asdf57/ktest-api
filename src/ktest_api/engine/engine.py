"""The engine: the nodes (SSH), the cluster (the Kubernetes API) and Ansible plays. It knows nothing
about its consumers. It records no changes and undoes nothing by itself. A caller gives it functions
for the log lines and the events."""

import copy
import io
import os
import tarfile
import threading
import time
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, TextIO

from .._api import PROGRESS_EVERY, Boot, Result, WaitResult, progress_line
from .._current import KtestError
from .ansible import AnsibleError, Runner
from .kube import Client as KubeClient
from .kube import KubeError, ListOptions, Ref, StatusError, applyable, count_states, decode, format_counts, is_not_found
from .proc import Context, background, run_command
from .proc import timestamp
from .site import Node, Site, resolve
from .ssh import Client as SSHClient
from .ssh import quote

RESTORE_DELETE_WAIT = 600.0  # seconds: the longest time that a restore waits until a deleted object is gone

Log = Callable[[str], None]
Event = Callable[[str, str, "dict[str, Any] | None"], None]  # name, node (or ""), attributes


@dataclass
class PendingReboot:
    """A reboot between its start and the new boot ID."""

    via: str
    old: str
    requested: float  # the wall-clock time
    deadline: float  # the monotonic time
    timeout: float


def is_local(path: str) -> bool:
    """True if the path is relative and stays inside its directory."""
    if path == "" or os.path.isabs(path) or "\x00" in path:
        return False
    clean = os.path.normpath(path)
    return clean != ".." and not clean.startswith("../")


def truncate(s: str, n: int) -> str:
    return s if len(s) <= n else s[:n] + "..."


@dataclass
class Env:
    """A loaded site: the cluster, the SSH client and the nodes."""

    site: Site
    kube: KubeClient
    ssh: SSHClient
    nodes: list[Node]


def load_env(ctx: Context, s: Site, warn: TextIO) -> Env:
    """Connect to the cluster of the site and resolve the nodes."""
    k = KubeClient(s.kubeconfig, s.kube_context)
    discovered = k.discover_nodes(ctx)
    nodes, warnings = [], []
    try:
        nodes, warnings = resolve(s, discovered)
    finally:
        for w in warnings:
            warn.write(f"warning: {w}\n")
    return Env(s, k, SSHClient(s.ssh), nodes)


class Engine:
    """The connections to the nodes and the cluster. Its public methods are the calls of the objects
    in ktest_api."""

    def __init__(
        self,
        site: Site,
        kube: KubeClient,
        ssh: SSHClient,
        nodes: list[Node],
        log: Log | None = None,
        event: Event | None = None,
    ) -> None:
        self.site = site
        self.kube = kube
        self.ssh = ssh
        self.nodes = nodes
        self.log: Log = log or (lambda line: None)
        self.event: Event = event or (lambda name, node, attrs: None)
        self.ansible = Runner(site.ansible, self.log)
        self.cwd = os.path.dirname(site.path)  # the directory of the local commands (t.shell)
        self.ctx = background()  # the context of the API calls (connect)
        self._lock = threading.Lock()
        self.pending_reboots: dict[str, PendingReboot] = {}
        self._inventory_once = threading.Lock()
        self._inventory: tuple[dict[str, Any] | None, Exception | None] | None = None
        self._group_vars: tuple[dict[str, Any] | None, Exception | None] | None = None

    def open(self, control: str) -> None:
        """Open the SSH connections to all nodes. control: a directory for their sockets."""
        self.ssh.multiplex(control)
        self.ssh.warm(self.nodes)

    def close(self) -> None:
        """Close the SSH connections."""
        self.ssh.close_masters(self.nodes)

    def node(self, name: str) -> Node:
        for n in self.nodes:
            if n.name == name:
                return n
        raise KtestError(f'unknown node "{name}"')

    def node_list(self) -> list[Node]:
        return list(self.nodes)

    def inventory(self) -> Any:
        """The node groups and vars from the Ansible inventory of the site. The engine reads the
        inventory at the first call."""
        with self._inventory_once:
            if self._inventory is None:
                try:
                    self._inventory = (self.ansible.inventory(), None)
                except AnsibleError as e:
                    self._inventory = (None, e)
        value, err = self._inventory
        if err is not None:
            raise err
        return copy.deepcopy(value)  # a test that changes the value must not change the next answer

    def group_vars(self) -> Any:
        """The vars of each inventory group, not merged. The engine reads them at the first call."""
        with self._inventory_once:
            if self._group_vars is None:
                try:
                    self._group_vars = (self.ansible.group_vars(), None)
                except AnsibleError as e:
                    self._group_vars = (None, e)
        value, err = self._group_vars
        if err is not None:
            raise err
        return copy.deepcopy(value)

    def exec(
        self, node: str, cmd: str | list[str], sudo: bool = False, timeout: float = 60, stdin: str | bytes | None = None
    ) -> Result:
        """Run cmd on the node, as the SSH user or under sudo. A list is an exact command (no shell)."""
        n = self.node(node)
        res = self.ssh.run(self.ctx.with_timeout(timeout), n, cmd, sudo, stdin or "")
        return Result(res.rc, res.stdout, res.stderr, res.duration)

    def boot_id(self, node: str) -> str:
        return self.ssh.boot_id(self.ctx.with_timeout(30), self.node(node))

    def reboot_begin(self, node: str, via: str, timeout: float) -> None:
        """Step 1 of node.reboot(): read the boot ID. Step 2 (the start of the reboot) is the reboot
        method of the caller."""
        n = self.node(node)
        seconds_left = timeout
        try:
            old = self.ssh.boot_id(self.ctx.with_timeout(30), n)
        except Exception as e:
            raise KtestError(f"reading boot ID before the reboot: {e}") from None
        pending = PendingReboot(via, old, time.time(), time.monotonic() + seconds_left, seconds_left)
        self.log(f"rebooting {n.name} via {via} (boot_id {old})")
        self.event("reboot.requested", n.name, {"backend": via, "boot_id": old})
        with self._lock:
            self.pending_reboots[n.name] = pending

    def reboot_end(self, node: str, error: str = "") -> Boot:
        """Step 3: wait for a new boot ID. If the reboot method failed (error), the reboot did not
        start, and this method raises KtestError."""
        ctx = self.ctx
        n = self.node(node)
        with self._lock:
            pending = self.pending_reboots.pop(n.name, None)
        if pending is None:
            raise KtestError(f"no reboot of {n.name} was started")
        if error:
            self.event("reboot.failed", n.name, {"backend": pending.via, "error": truncate(error, 300)})
            raise KtestError(f"reboot of {n.name} via {pending.via}: {error}")
        return self.await_reboot(ctx, n, pending)

    def await_reboot(self, ctx: Context, n: Node, pending: PendingReboot) -> Boot:
        """Return the Boot when the node answers with a different boot ID.

        Raises KtestError if the boot ID does not change before the deadline."""
        issued = timestamp()
        self.event("reboot.issued", n.name, None)
        down: str | None = None
        first = True
        while True:
            if time.monotonic() > pending.deadline:
                raise KtestError(
                    f"reboot of {n.name}: boot ID still {pending.old} after {pending.timeout:g}s"
                    f" (down seen: {'yes' if down else 'no'})"
                )
            # Check before the sleep: some reboot methods return only when the node is back.
            if not first:
                e = ctx.sleep(3)
                if e is not None:
                    raise KtestError(str(e))
            first = False
            try:
                bid = self.ssh.boot_id(ctx.with_timeout(15), n)
            except Exception:
                if down is None:
                    down = timestamp()
                    self.event("node.unreachable", n.name, None)
                    self.log(f"{n.name} is down")
                continue
            if bid != pending.old:
                up = timestamp()
                self.event("node.booted", n.name, {"boot_id": bid})
                self.log(
                    f"{n.name} is back with boot_id {bid},"
                    f" {time.time() - pending.requested:.0f}s after the reboot was requested"
                )
                return Boot(n.name, pending.old, bid, issued, down, up)

    def k8s_apply(self, manifest: str) -> list[dict[str, Any]]:
        """Apply the objects in the manifest as they are. Return the old state of each object, in the
        order of the manifest: {"ref": ..., "old": the object before the apply, or None}."""
        ctx = self.ctx
        try:
            objs = decode(manifest)
        except KubeError as e:
            raise KtestError(str(e)) from None
        changes: list[dict[str, Any]] = []
        for obj in objs:
            ref = self.kube.ref_of(ctx, obj)
            old = self.kube.get(ctx, ref)
            self.event("k8s.apply", "", {"ref": str(ref)})
            self.kube.apply(ctx, obj)
            changes.append({"ref": ref.to_json(), "old": old})
        return changes

    def k8s_restore(self, ref: dict[str, Any], old: dict[str, Any] | None) -> None:
        """Restore an object to its old state: apply the old object again, or delete the object if it
        did not exist (and wait until it is gone)."""
        r = Ref.from_json(ref)
        self.event("k8s.restore", "", {"ref": str(r)})
        if old is None:
            self.kube.delete(self.ctx, r, RESTORE_DELETE_WAIT, self.log)
        else:
            self.kube.apply(self.ctx, applyable(old))

    def k8s_get(self, api_version: str, kind: str, name: str, namespace: str | None = None) -> dict[str, Any] | None:
        return self.kube.get(self.ctx, Ref(api_version, kind, name, namespace or ""))

    def k8s_list(
        self,
        api_version: str,
        kind: str,
        namespace: str | None = None,
        all_namespaces: bool = False,
        label_selector: str | None = None,
        field_selector: str | None = None,
    ) -> list[dict[str, Any]]:
        opts = ListOptions(
            api_version, kind, namespace or "", all_namespaces, label_selector or "", field_selector or ""
        )
        return self.kube.list(self.ctx, opts)

    def k8s_logs(self, namespace: str, pod: str, container: str | None, tail: int | None, previous: bool) -> str | None:
        """The log of a container of a pod, from the API. None if the pod does not exist."""
        query = {"container": container or "", "tailLines": str(tail) if tail is not None else ""}
        if previous:
            query["previous"] = "true"
        path = (
            f"/api/v1/namespaces/{urllib.parse.quote(namespace, safe='')}/pods/{urllib.parse.quote(pod, safe='')}/log"
        )
        try:
            data = self.kube.request_bytes(self.ctx, "GET", path, {k: v for k, v in query.items() if v})
        except StatusError as e:
            if is_not_found(e) and self.k8s_get("v1", "Pod", pod, namespace) is None:
                return None
            raise
        return data.decode(errors="replace")

    def k8s_patch(
        self, api_version: str, kind: str, name: str, patch: Any, namespace: str | None = None, type: str = "merge"
    ) -> dict[str, Any] | None:
        """Patch the object. Return the object before the patch (None if it did not exist)."""
        ctx = self.ctx
        ref = Ref(api_version, kind, name, namespace or "")
        old = self.kube.get(ctx, ref)
        self.event("k8s.patch", "", {"ref": str(ref), "patch": patch})
        self.kube.patch(ctx, ref, type, patch)
        return old

    def k8s_delete(self, api_version: str, kind: str, name: str, namespace: str | None = None, wait: float = 0) -> None:
        ctx = self.ctx
        ref = Ref(api_version, kind, name, namespace or "")
        self.event("k8s.delete", "", {"ref": str(ref)})
        self.kube.delete(ctx, ref, wait)

    def play(
        self, play: str, limit: str | None = None, vars: dict[str, Any] | None = None, env: dict[str, str] | None = None
    ) -> None:
        """Run the play."""
        ctx = self.ctx
        self.ansible.available()
        path = self.ansible.resolve(play)
        if not os.path.exists(path):
            raise KtestError(f"play {play}: {path} does not exist")
        self.event("ansible.play", limit or "", {"play": play, "vars": vars})
        self.ansible.play(ctx, play, limit or "", vars, env)

    def wait_node_ready(self, node: str, timeout: float, boot_id: str | None = None) -> WaitResult:
        ctx = self.ctx
        n = self.node(node)
        start = reported = time.monotonic()
        last: Any = None
        while True:
            status = "the API does not answer"
            try:
                st = self.kube.node_status(ctx, n.name)
            except KubeError as e:
                last = str(e)
            else:
                last = st.to_json()
                if st.ready and (not boot_id or st.boot_id == boot_id):
                    self.event("node.ready", n.name, {"boot_id": st.boot_id})
                    return WaitResult(True, time.monotonic() - start, last)
                status = "Ready, old boot" if st.ready else "not Ready"
            if time.monotonic() - reported >= PROGRESS_EVERY:
                reported = time.monotonic()
                self.log(progress_line(f"{n.name} Ready", reported - start, timeout, status))
            if time.monotonic() - start > timeout:
                return WaitResult(False, time.monotonic() - start, last)
            e = ctx.sleep(2)
            if e is not None:
                raise KtestError(str(e))

    def wait_pods_settled(self, node: str, timeout: float, interval: float, namespace: str | None = None) -> WaitResult:
        ctx = self.ctx
        n = self.node(node)
        start = reported = time.monotonic()
        while True:
            state: dict[str, Any] = {}
            settled = False
            try:
                states = self.kube.pods_on_node(ctx, n.name, (namespace or ""))
            except KubeError as e:
                state["error"] = str(e)
            else:
                unsettled = [s for s in states if not s.settled]
                settled = not unsettled
                counts = count_states(states)
                state["counts"] = counts
                state["summary"] = format_counts(counts)
                state["unsettled"] = [s.to_json() for s in unsettled[:20]]
                state["pods"] = len(states)
            if settled:
                self.event("pods.settled", n.name, {"pods": state["pods"]})
                return WaitResult(True, time.monotonic() - start, state)
            if time.monotonic() - reported >= PROGRESS_EVERY:
                reported = time.monotonic()
                status = state.get("summary") or state.get("error")
                self.log(progress_line(f"pods settled on {n.name}", reported - start, timeout, status))
            if time.monotonic() - start > timeout:
                return WaitResult(False, time.monotonic() - start, state)
            e = ctx.sleep(interval)
            if e is not None:
                raise KtestError(str(e))

    def local_exec(
        self, cmd: str, timeout: float = 60, env: dict[str, str] | None = None, cwd: str = "", stream: bool = False
    ) -> Result:
        """Run sh -c cmd on this machine, in cwd. A relative cwd is relative to the directory of the
        site file. Without cwd: the directory of the site file. With stream, each line of stdout and
        stderr also goes to the log when it arrives ("shell| <line>").

        Raises KtestError if cwd is not a directory."""
        ctx = self.ctx
        directory = os.path.join(self.cwd, os.path.expanduser(cwd)) if cwd else self.cwd
        if not os.path.isdir(directory):
            raise KtestError(f"local command: {directory} is not a directory")
        self.event("local.exec", "", {"cmd": truncate(cmd, 300), "cwd": directory})
        environ = dict(os.environ)
        environ.update(env or {})
        on_line = (lambda line: self.log("shell| " + line)) if stream else None
        done = run_command(ctx.with_timeout(timeout), ["sh", "-c", cmd], cwd=directory, env=environ, on_line=on_line)
        return Result(
            done.rc if done.rc >= 0 else -1,
            done.stdout.decode(errors="replace"),
            done.stderr.decode(errors="replace"),
            done.duration,
        )

    def pull(self, node: str, remote: str, local: str, timeout: float) -> None:
        """Copy the files in a node directory to the local directory `local` (tar over SSH)."""
        n = self.node(node)
        res = self.ssh.run(self.ctx.with_timeout(timeout), n, f"tar -C {quote(remote)} -cf - .", True)
        if res.rc != 0:
            raise KtestError(f"reading {remote} on {n.name}: rc={res.rc} {res.stderr.strip()}")
        os.makedirs(local, exist_ok=True)
        with tarfile.open(fileobj=io.BytesIO(res.raw_stdout), mode="r:") as tar:
            for member in tar:
                name = os.path.normpath(member.name)
                if not member.isreg() or not is_local(name):
                    continue
                f = tar.extractfile(member)
                if f is None:
                    continue
                path = os.path.join(local, name)
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "wb") as out:
                    out.write(f.read())
