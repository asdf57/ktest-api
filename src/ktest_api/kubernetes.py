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
from typing import TYPE_CHECKING, get_args

from . import _values
from ._current import InvalidValue, Error
from . import _inventory as inv
from ._kube import Client as KubeClient
from ._kube import ListOptions, Ref, StatusError, applyable, decode
from ._kube import is_not_found
from ._proc import background
from ._json import JSON, Json, JSONInput, JSONValue, get_dict, plain
from .net import NetNS
from .result import Handle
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
class Pod:
    """A pod as the API reports it. pod.netns is its network namespace, on its node (ktest_api.net)."""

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
        """The pod of an API object. Without nodes, pod.netns raises Error.

        Returns:
            The Pod.

        Raises:
            JSONError: a field of the object has a wrong type."""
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

    @property
    def label(self) -> str:
        """The name in the form namespace/name.

        Returns:
            "namespace/name".

        Raises:
            Nothing."""
        return f"{self.namespace}/{self.name}"

    @property
    def netns(self) -> NetNS:
        """The network namespace of the pod, on its node. ktest-api enters it with nsenter, as root.

        Returns:
            The NetNS of the pod.

        Raises:
            Error: the pod is not on a node yet, or it came from a Kubernetes client without Nodes (use a
                Platform), or the node of the pod is not in the inventory."""
        if self._nodes is None:
            raise Error(f"pod {self.label}: no SSH access to its node: get it from Platform.k8s.pods()")
        if not self.node:
            raise Error(f"pod {self.label} is not scheduled on a node")
        try:
            node = self._nodes.get(self.node)
        except KeyError as e:
            raise Error(f"pod {self.label}: its node {self.node} is not in the inventory") from e
        return NetNS(node, self)

    @property
    def runtime_uid(self) -> str:
        """The UID of the pod in the container runtime (node.cri). For a static pod, the API shows a mirror
        pod with a different UID. The runtime UID is in the annotation kubernetes.io/config.mirror of the
        mirror pod. For other pods, the two UIDs are equal.

        Returns:
            The runtime UID.

        Raises:
            JSONError: the annotation is not a string."""
        return self.raw.str("metadata", "annotations", "kubernetes.io/config.mirror", default=self.uid)

    @property
    def running(self) -> bool:
        """Tells if the pod runs.

        Returns:
            True if the phase is Running, each container is ready, and the pod is not being deleted.

        Raises:
            Nothing."""
        return self.phase == "Running" and self.ready and not self.deleting


class Kubernetes:
    """A Kubernetes cluster, through its API.

        k8s = ktest_api.Kubernetes("~/.kube/config")
        k8s.pods("kube-system")

    kubeconfig: the kubeconfig file. Default: $KUBECONFIG, then ~/.kube/config.
    context: the context of the kubeconfig to use. Default: its current-context.

    Raises Error if there is no kubeconfig, or if it is not valid."""

    def __init__(self, kubeconfig: str | None = None, *, context: str | None = None) -> None:
        path = kubeconfig or os.environ.get("KUBECONFIG") or "~/.kube/config"
        if not os.path.exists(os.path.expanduser(path)):
            raise Error(f"no kubeconfig at {path}: give kubeconfig or set KUBECONFIG")
        self._api = KubeClient(abs_path(path), context or "")
        self.host: str = self._api.host  # the URL of the API server
        self.nodes: "Nodes | None" = None  # Nodes(kubernetes=self) sets it: then pod.run works

    def version(self) -> str:
        """The version of the API server, for example "v1.31.2".

        Returns:
            The version.

        Raises:
            KubeError: the API refuses the call or does not answer."""
        return self._api.server_version(background().with_timeout(30))

    def discover(self) -> builtins.list[inv.Discovered]:
        """The nodes of the cluster, with their addresses (for Nodes(kubernetes=...)).

        Returns:
            One entry for each node.

        Raises:
            KubeError: the API refuses the call or does not answer."""
        return self._api.discover_nodes(background().with_timeout(60))

    def apply(self, manifest: str | Mapping[str, JSONInput] | Sequence[Mapping[str, JSONInput]]) -> Handle:
        """Server-side apply YAML or JSON text, a dict, or a list of dicts, as it is.

        Returns:
            A Handle. Its undo() restores each object, newest first: it applies the old object again, or
            deletes an object that did not exist before.

        Raises:
            KubeError: the manifest is not valid YAML or JSON, an object has no apiVersion, kind or
                metadata.name, the API does not know the kind, or the API refuses the apply."""
        if isinstance(manifest, Mapping):
            text = json.dumps(plain(manifest))
        elif isinstance(manifest, str):
            text = manifest
        else:
            text = "\n---\n".join(json.dumps(plain(m)) for m in manifest)
        objs = decode(text)
        changes: builtins.list[tuple[Ref, JSON | None]] = []
        for obj in objs:
            ref = self._api.ref_of(background(), obj)
            old = self._api.get(background(), ref)
            self._api.apply(background(), obj)
            changes.append((ref, old))
        return Handle(lambda: self._restore(changes))

    def _restore(self, changes: builtins.list[tuple[Ref, JSON | None]]) -> None:
        """Restore the objects of one apply, the last one first: apply the old object again, or delete
        an object that did not exist (and wait until it is gone)."""
        for ref, old in reversed(changes):
            if old is None:
                self._api.delete(background(), ref, RESTORE_DELETE_WAIT, log.info)
            else:
                self._api.apply(background(), applyable(old))

    def get(self, api_version: str, kind: str, name: str, namespace: str | None = None) -> Json | None:
        """Read one object.

        Returns:
            The object, or None if it does not exist.

        Raises:
            InvalidValue: an apiVersion, a kind, a name or a namespace has a wrong form.
            KubeError: the API refuses the call or does not answer."""
        _values.object_ref(api_version, kind, name, namespace)
        found = self._api.get(background(), Ref(api_version, kind, name, namespace or ""))
        return Json(found) if found is not None else None

    def logs(
        self, namespace: str, pod: str, container: str | None = None, tail: int | None = None, previous: bool = False
    ) -> str | None:
        """The log of a container of a pod, from the API: the stdout and the stderr in order. container is
        needed for a pod with more than one container. tail gives only the last lines. previous=True gives
        the log of the last container that ended, for example before a restart.

        Returns:
            The log, or None if the pod does not exist.

        Raises:
            InvalidValue: a namespace, a pod or a container name has a wrong form.
            KubeError: the API refuses, for example when there is no earlier container, or does not
                answer."""
        _values.object_ref("v1", "Pod", pod, namespace)
        if container is not None:
            _values.container(container)
        query = {"container": container or "", "tailLines": str(tail) if tail is not None else ""}
        if previous:
            query["previous"] = "true"
        ns, name = urllib.parse.quote(namespace, safe=""), urllib.parse.quote(pod, safe="")
        path = f"/api/v1/namespaces/{ns}/pods/{name}/log"
        try:
            data = self._api.request_bytes(background(), "GET", path, {k: v for k, v in query.items() if v})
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

        Returns:
            The objects. The list is empty if there is none.

        Raises:
            InvalidValue: an apiVersion, a kind or a namespace has a wrong form.
            KubeError: the API refuses the call or does not answer."""
        _values.object_ref(api_version, kind, None, namespace)
        opts = ListOptions(
            api_version, kind, namespace or "", all_namespaces, label_selector or "", field_selector or ""
        )
        return [Json(get_dict(i)) for i in self._api.list(background(), opts)]

    def pods(
        self,
        namespace: str | None = None,
        selector: str | None = None,
        node: "Node | str | None" = None,
        name: str | None = None,
    ) -> builtins.list[Pod]:
        """The pods by namespace (None: all namespaces), label selector, node, and name regexp.

        Returns:
            The pods. The list is empty if no pod matches.

        Raises:
            InvalidValue: the namespace has a wrong form.
            re.error: `name` is not a valid regexp.
            KubeError: the API refuses the call or does not answer."""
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
        deleted.

        Returns:
            The running pods. The list is empty if no pod matches.

        Raises:
            InvalidValue: the namespace has a wrong form.
            re.error: `name` is not a valid regexp.
            KubeError: the API refuses the call or does not answer."""
        return [p for p in self.pods(namespace, selector, node, name) if p.running]

    def namespace(self, name: str, labels: Mapping[str, str] | None = None) -> Handle:
        """Create the namespace `name` (apply).

        Returns:
            A Handle. Its undo() deletes the namespace and all objects in it, if this call made it.

        Raises:
            KubeError: the API refuses the call or does not answer."""
        metadata: dict[str, JSONInput] = {"name": name}
        if labels:
            metadata["labels"] = dict(labels)
        return self.apply({"apiVersion": "v1", "kind": "Namespace", "metadata": metadata})

    def label(
        self, api_version: str, kind: str, name: str, labels: Mapping[str, str | None], namespace: str | None = None
    ) -> Handle:
        """Set labels on an object. None removes a label. For example:
        api.k8s.label("v1", "Node", "beelink", {"lab/flannel": None}).

        Returns:
            A Handle. Its undo() sets the old values again.

        Raises:
            InvalidValue: an apiVersion, a kind, a name or a namespace has a wrong form.
            KubeError: the API refuses the call or does not answer."""
        return self.patch(api_version, kind, name, {"metadata": {"labels": dict(labels)}}, namespace=namespace)

    def annotate(
        self,
        api_version: str,
        kind: str,
        name: str,
        annotations: Mapping[str, str | None],
        namespace: str | None = None,
    ) -> Handle:
        """Set annotations on an object, as label() sets labels.

        Returns:
            A Handle. Its undo() sets the old values again.

        Raises:
            InvalidValue: an apiVersion, a kind, a name or a namespace has a wrong form.
            KubeError: the API refuses the call or does not answer."""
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
        """Patch an object (type "merge", "strategic" or "json").

        Returns:
            A Handle. For a merge or a strategic patch, its undo() sets the old values of the changed keys
            again, with a merge patch. For a json patch, its undo() raises Error: a json patch has no undo.

        Raises:
            InvalidValue: a reference or the type has a wrong form.
            KubeError: the API refuses the call or does not answer."""
        _values.object_ref(api_version, kind, name, namespace)
        _values.one_of(type, ("merge", "strategic", "json"), "patch type")
        body = plain(patch)
        ref = Ref(api_version, kind, name, namespace or "")
        old = self._api.get(background(), ref)
        self._api.patch(background(), ref, type, body)
        return Handle(lambda: self._unpatch(ref, type, old or {}, body))

    def _unpatch(self, ref: Ref, type: str, old: JSONValue, body: JSONValue) -> None:
        """Set the old values of the keys that a patch changed, with a merge patch."""
        if type == "json":
            raise Error(f"{ref.kind} {ref.name}: a json patch has no undo")
        self._api.patch(background(), ref, "merge", inverse_merge(old, body))

    def delete(self, api_version: str, kind: str, name: str, namespace: str | None = None, wait: Duration = 0) -> None:
        """Delete the object. With wait, wait until it is gone.

        Raises:
            InvalidValue: an apiVersion, a kind, a name or a namespace has a wrong form.
            KubeError: the API refuses the delete or does not answer, or the object is still there after
                `wait`."""
        _values.object_ref(api_version, kind, name, namespace)
        self._api.delete(background(), Ref(api_version, kind, name, namespace or ""), seconds(wait))

    def scale(self, kind: ScaleKind, name: str, namespace: str, replicas: int) -> Handle:
        """Set the replicas of a Deployment, StatefulSet or ReplicaSet.

        Returns:
            A Handle. Its undo() sets the old count again.

        Raises:
            InvalidValue: another kind, a negative count, or a name or namespace of a wrong form.
            KubeError: the API refuses the call or does not answer."""
        _values.one_of(kind, get_args(ScaleKind), "kind that scale() changes")
        if replicas < 0:
            raise InvalidValue(f"replicas {replicas}: give 0 or more")
        return self.patch("apps/v1", kind, name, {"spec": {"replicas": replicas}}, namespace=namespace)

    def rollout_restart(self, kind: RestartKind, name: str, namespace: str) -> None:
        """Do what `kubectl rollout restart` does: put a time stamp on the pod template. Then the controller
        replaces each pod. A restart has no undo.

        Raises:
            InvalidValue: another kind, or a name or namespace of a wrong form.
            KubeError: the API refuses the call or does not answer."""
        _values.one_of(kind, get_args(RestartKind), "kind that rollout_restart() restarts")
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        patch = {"spec": {"template": {"metadata": {"annotations": {"kubectl.kubernetes.io/restartedAt": stamp}}}}}
        self.patch("apps/v1", kind, name, patch, namespace=namespace, type="strategic")

    def boot_id(self, node: "Node | str") -> str:
        """The boot ID that the API reports for the node (status.nodeInfo.bootID).

        Returns:
            The boot ID, or "" if the node does not exist or reports none.

        Raises:
            InvalidValue: the node name has a wrong form.
            KubeError: the API refuses the call or does not answer."""
        obj = self.get("v1", "Node", name_of(node)) or Json()
        return obj.str("status", "nodeInfo", "bootID", default="")
