"""The Kubernetes client: objects, pods and their logs, through the API server."""

from __future__ import annotations

import builtins
import copy
import json
import logging
import os
import re
import time
import urllib.parse
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, get_args, override

from . import _values
from ._current import CommandFailed, InvalidValue, KtestError
from .engine import inventory as inv
from .engine.kube import Client as KubeClient
from .engine.kube import ListOptions, Ref, StatusError, applyable, decode
from .engine.kube import is_not_found
from .engine.proc import background
from ._json import JSON, Json, JSONInput, JSONValue, get_dict, plain
from .net import Endpoint, pod_netns_command
from .result import Handle, Result
from ._util import Duration, abs_path, name_of, seconds
from ._values import RestartKind, ScaleKind

if TYPE_CHECKING:
    from .node import Node, Nodes

log = logging.getLogger("ktest_api")


RESTORE_DELETE_WAIT = 600.0  # seconds: the longest time that an undo waits until a deleted object is gone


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
        self.api = KubeClient(abs_path(path), context or "")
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
            fields = f"spec.nodeName={name_of(node)}"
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
        obj = self.get("v1", "Node", name_of(node)) or Json()
        return obj.str("status", "nodeInfo", "bootID", default="")
