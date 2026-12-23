"""The Kubernetes client: objects, pods and their logs, through the API server."""

from __future__ import annotations

import builtins
import copy
import datetime
import json
import logging
import os
import re
import time
from collections.abc import Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any, get_args

from . import _values
from ._json import dig, plain
from ._kube import NODE_CONFIGZ, NODE_STATS, ListOptions, Ref, applyable, decode, is_not_found
from ._kube import Client as KubeClient
from ._kube_models import (
    MIRROR,
    ContainerUsage,
    Endpoint,
    EndpointPort,
    Event,
    Health,
    HealthCheck,
    InterfaceUsage,
    K8sNode,
    KubeletConfig,
    NodeCondition,
    NodeUsage,
    Pod,
    PodContainer,
    PodUsage,
    ServiceEndpoints,
    ServicePort,
    Taint,
    Toleration,
    Workload,
)
from ._proc import Deadline
from ._util import Duration, abs_path, name_of, node_selector, seconds, setting
from ._values import RestartKind, ScaleKind
from .errors import InvalidValue, KubeNotFound, NotFound, StatusError
from .limits import Limits, refuse_kind, refuse_write
from .result import Handle, Items, LogLine, LogText, log_lines, log_since

__all__ = [
    "MIRROR",
    "ContainerUsage",
    "Endpoint",
    "EndpointPort",
    "Event",
    "Health",
    "HealthCheck",
    "InterfaceUsage",
    "K8sNode",
    "KubeletConfig",
    "Kubernetes",
    "NodeCondition",
    "NodeUsage",
    "Pod",
    "PodContainer",
    "PodUsage",
    "ServiceEndpoints",
    "ServicePort",
    "Taint",
    "Toleration",
    "Workload",
    "inverse_merge",
]

if TYPE_CHECKING:
    from .node import Node

log = logging.getLogger("ktest_api")


# The messages of the API (code 400) for a log that is not there: a container that the pod does not have,
# and no earlier container (previous=True).
LOG_NOT_THERE = ("is not valid for pod", "not found")
SERVICE_NAME_LABEL = "kubernetes.io/service-name"  # the label of an EndpointSlice that names its Service
RESTORE_DELETE_WAIT = 600.0  # seconds: the longest time that an undo waits until a deleted object is gone


def inverse_merge(old: Any, patch: Any) -> Any:
    """The JSON merge patch that sets the values that `patch` changes back to their values in `old` (RFC
    7386). The undo of k8s.patch() uses it.

    Returns:
        The inverse merge patch. A key that was not in `old` gets null: the merge patch removes it. If
        `patch` is not an object, a copy of `old`.

    Raises:
        Nothing."""
    if not isinstance(patch, dict):
        return copy.deepcopy(old)
    before = old if isinstance(old, dict) else {}
    back: dict[str, Any] = {}
    for key, value in patch.items():
        if key not in before:
            back[key] = inverse_merge({}, value) if isinstance(value, dict) else None
        elif isinstance(value, dict) and isinstance(before[key], dict):
            back[key] = inverse_merge(before[key], value)
        else:
            back[key] = copy.deepcopy(before[key])
    return back


class Kubernetes:
    """A Kubernetes cluster, through its API.

        k8s = ktest_api.Kubernetes("~/.kube/lab")
        k8s.pods("kube-system")

    kubeconfig: the kubeconfig file. Default: $KTEST_KUBECONFIG. ktest-api does not read $KUBECONFIG
        or ~/.kube/config.
    context: the context of the kubeconfig to use. Default: its current-context.
    limits: the guards that the client enforces (ktest_api.Limits): read_only, kinds and max_seconds. A
        refused request raises Refused, and the client does not send it. Default: no limits.

    Raises InvalidValue if no kubeconfig is given, NotFound if the file does not exist, and KubeError if
    it is not valid."""

    def __init__(
        self, kubeconfig: str | None = None, *, context: str | None = None, limits: Limits | None = None
    ) -> None:
        """Read the kubeconfig. Sends no request to the API.

        Raises:
            InvalidValue: kubeconfig is None and KTEST_KUBECONFIG is not set.
            TypeError: kubeconfig or context is not a str or None, or limits is not a Limits or None.
            NotFound: the kubeconfig file does not exist.
            KubeError: the kubeconfig cannot be read, is not valid, or has no such context."""
        _values.optional_text(kubeconfig, "kubeconfig")
        _values.optional_text(context, "context")
        if limits is not None:
            _values.instance(limits, Limits, "limits")
        path = setting(kubeconfig, "KTEST_KUBECONFIG")
        if path is None:
            raise InvalidValue("no kubeconfig: pass kubeconfig= or set KTEST_KUBECONFIG")
        _values.plain_text(path, "kubeconfig")
        if not os.path.exists(os.path.expanduser(path)):
            raise NotFound(f"no kubeconfig at {path}")
        self._api = KubeClient(abs_path(path), context or "", limits)
        self.host: str = self._api.host  # the URL of the API server

    def version(self) -> str:
        """The version of the API server, for example "v1.31.2".

        Returns:
            The version.

        Raises:
            KubeError: the API refuses the call (a StatusError with .code).
            JSONError: the answer of the API is not a JSON object, or it has no gitVersion.
            Unreachable: the API does not answer.
            WaitTimeout: the API does not answer in 30 s (at most Limits.max_seconds)."""
        return self._api.server_version(Deadline(30))

    def health(self, raw: bool = False) -> Health:
        """The health of the API server: the fixed requests GET /readyz?verbose and GET /livez?verbose. A
        failed check is an answer, not an error: the endpoint answers 500, and the Health tells it. The
        requests need no kind: Limits.kinds does not apply. Limits.read_only allows them.
        raw=True: .raw holds the two texts. Else .raw is None.

        Returns:
            The Health: ready, live and each check with its reason.

        Raises:
            KubeError: the API answers a call with a code that is not 2xx or 500 (a StatusError with .code),
                for example 403. A 2xx code is healthy.
            JSONError: a check line has a wrong form.
            Unreachable: the API does not answer.
            WaitTimeout: the API does not answer in 30 s (at most Limits.max_seconds)."""
        _values.boolean(raw, "raw")
        deadline = Deadline(30)
        ready, readyz = self._api.health(deadline, "readyz")
        live, livez = self._api.health(deadline, "livez")
        return Health.from_raw(ready, readyz, live, livez, raw)

    def apply(self, manifest: str | Mapping[str, Any] | Sequence[Mapping[str, Any]]) -> Handle:
        """Server-side apply YAML or JSON text, a dict, or a list of dicts, as it is.

        apply() applies the objects in order. If one fails, the objects before it stay applied, and no
        Handle comes back.

        Returns:
            A Handle. Its undo() restores each object, newest first. It applies the old object again. It
            deletes an object that did not exist before, and waits up to 600 s until it is gone. An object
            that is gone already is not an error. The undo() raises the errors of Handle.undo().

        Raises:
            InvalidValue: the manifest has a value that is not JSON, or is not valid YAML or JSON. Or an
                object has no apiVersion, kind or metadata.name, or an apiVersion has more than one "/".
            TypeError: the manifest is not a str, a mapping or a list of mappings. Nothing is sent.
            KubeNotFound: the API answers 404, for example because the namespace of an object does not
                exist.
            KubeError: the API does not know the kind, or refuses the apply (a StatusError with .code).
            JSONError: the answer of the API is not a JSON object.
            Unreachable: the API does not answer.
            Refused: Limits.read_only is True (the first check: nothing is checked or sent), or Limits.kinds
                does not have the kind of an object (nothing is sent).
            WaitTimeout: the API does not answer in 60 s (at most Limits.max_seconds)."""
        refuse_write(self._api.limits, self.host, "apply()")
        if isinstance(manifest, str):
            text = manifest
        elif isinstance(manifest, Mapping):
            text = json.dumps(plain(manifest))
        elif isinstance(manifest, (builtins.list, tuple)):
            text = "\n---\n".join(json.dumps(plain(_values.mapping(m, "an item of manifest"))) for m in manifest)
        else:
            raise TypeError(f"manifest must be a str, a mapping or a list of mappings, not {type(manifest).__name__}")
        objs = decode(text)
        for obj in objs:
            refuse_kind(self._api.limits, str(obj.get("kind") or ""))
        changes: builtins.list[tuple[Ref, dict[str, Any] | None]] = []
        for obj in objs:
            ref = self._api.ref_of(Deadline(), obj)
            old = self._api.get(Deadline(), ref)
            self._api.apply(Deadline(), obj)
            changes.append((ref, old))
        return Handle(lambda: self._restore(changes))

    def _restore(self, changes: builtins.list[tuple[Ref, dict[str, Any] | None]]) -> None:
        """Restore the objects of one apply, the last one first: apply the old object again, or delete
        an object that did not exist (and wait until it is gone). Returns nothing. The method skips a
        KubeNotFound of the delete.
        Raises KubeNotFound if the namespace of an object to apply again is gone.
        Raises KubeError if the API refuses a call. Raises JSONError and Unreachable.
        Raises WaitTimeout if the API does not answer in 60 s, or a deleted object is still there after
        RESTORE_DELETE_WAIT."""
        for ref, old in reversed(changes):
            if old is None:
                try:
                    self._api.delete(Deadline(), ref, RESTORE_DELETE_WAIT, log.info)
                except KubeNotFound:
                    pass  # the object is gone already: that is the old state
            else:
                self._api.apply(Deadline(), applyable(old))

    def get(self, api_version: str, kind: str, name: str, namespace: str | None = None) -> dict[str, Any] | None:
        """Read one object.

        Returns:
            The object, or None if it does not exist or its namespace does not exist (the API answers
            404).

        Raises:
            Refused: Limits.kinds does not have the kind. Nothing is sent.
            InvalidValue: an apiVersion, a kind, a name or a namespace has a wrong form.
            TypeError: a part is not a str, or the name is None.
            KubeError: the API does not know the kind, or refuses the call (a StatusError with .code).
            JSONError: the answer of the API is not a JSON object, or has no metadata.name.
            Unreachable: the API does not answer.
            WaitTimeout: the API does not answer in 60 s (at most Limits.max_seconds)."""
        return self._get(api_version, kind, name, namespace)

    def _get(
        self,
        api_version: str,
        kind: str,
        name: str,
        namespace: str | None = None,
        deadline: Deadline | None = None,
    ) -> dict[str, Any] | None:
        """Read one object with an optional Deadline. Returns the object or None. Raises the errors of
        get()."""
        _values.object_ref(api_version, kind, name, namespace)
        return self._api.get(deadline or Deadline(), Ref(api_version, kind, name, namespace or ""))

    def logs(
        self,
        namespace: str,
        pod: str,
        container: str | None = None,
        previous: bool = False,
        tail: int | None = None,
        max_bytes: int | None = None,
    ) -> LogText | None:
        """The log of a container of a pod, from the API: the stdout and the stderr in order.
        container: the container. A pod with more than one container needs it.
        tail: only the last lines.
        previous: True gives the log of the last container that ended, for example before a restart.
        max_bytes: the text has at most this many bytes of the log, from the start of the lines that tail
        selects. The API sends one byte more (limitBytes = max_bytes + 1). Thus .truncated tells if the log
        is longer. .truncated tells only the byte cut: tail is a selection of lines, not a cut.

        Returns:
            The LogText (text "" if the container wrote nothing), or None in these cases:
            - The API answers 404, and a second read finds no pod (the pod or the namespace does not
              exist).
            - The API answers 400, and its message contains "is not valid for pod" (the pod has no such
              container) or "not found" (previous=True and the container has no earlier run). This is
              a match of the message text: a 400 with another message raises StatusError.

        Raises:
            Refused: Limits.kinds does not have the kind Pod. Nothing is sent.
            InvalidValue: a namespace, a pod or a container name has a wrong form, or tail or max_bytes
                is less than 1.
            TypeError: the namespace, the pod or the container is not a str, tail or max_bytes is not an
                int, or previous is not a bool.
            KubeNotFound: the API answers 404, but the pod exists.
            KubeError: the API does not know the kind, or refuses the call (a StatusError with .code).
            JSONError: the answer of the API is not a JSON object.
            Unreachable: the API does not answer.
            WaitTimeout: the API does not answer in 60 s (at most Limits.max_seconds)."""
        _values.object_ref("v1", "Pod", pod, _values.namespace(namespace))
        if container is not None:
            _values.container(container)
        _values.optional_count(tail, "tail")
        _values.optional_count(max_bytes, "max_bytes")
        _values.boolean(previous, "previous")
        query = {
            "container": container or "",
            "tailLines": str(tail) if tail is not None else "",
            "limitBytes": str(max_bytes) if max_bytes is not None else "",
        }
        if previous:
            query["previous"] = "true"
        try:
            data, truncated = self._api.pod_log(Deadline(), namespace, pod, {k: v for k, v in query.items() if v})
        except StatusError as e:
            if is_not_found(e) and self.get("v1", "Pod", pod, namespace) is None:
                return None
            if e.code == 400 and any(m in str(e) for m in LOG_NOT_THERE):
                return None
            raise
        return LogText(data.decode(errors="replace"), truncated)

    def log_lines(
        self,
        namespace: str,
        pod: str,
        container: str | None = None,
        previous: bool = False,
        since: datetime.datetime | None = None,
        tail: int | None = None,
        max_bytes: int | None = None,
    ) -> Items[LogLine] | None:
        """The lines of the log of a container of a pod, from the API, each with its time. The API gets
        timestamps=true. The answer is buffered: all lines come at once. container and previous are as in
        logs().
        since: only the lines from this time on (sinceTime). The API takes it to the second (rounded down), so
        the first lines can be up to 1 s older. A datetime without a time zone is the local time of this
        machine.
        tail: only the last lines (after since).
        max_bytes: the API sends at most this many bytes, from the start of the lines that tail selects, with
        the time of each line. The method skips the line that the limit cuts. .truncated of the Items tells only
        the byte cut: tail is a selection of lines, not a cut.

        Returns:
            The lines as Items (empty if the container wrote nothing), or None in the cases of logs().

        Raises:
            Refused: Limits.kinds does not have the kind Pod. Nothing is sent.
            InvalidValue: a namespace, a pod or a container name has a wrong form, or tail or max_bytes
                is less than 1.
            TypeError: the namespace, the pod or the container is not a str, tail or max_bytes is not an
                int, previous is not a bool, or since is not a datetime.
            KubeNotFound: the API answers 404, but the pod exists.
            KubeError: the API does not know the kind, or refuses the call (a StatusError with .code).
            JSONError: the answer of the API is not a JSON object.
            Unreachable: the API does not answer.
            WaitTimeout: the API does not answer in 60 s (at most Limits.max_seconds)."""
        _values.object_ref("v1", "Pod", pod, _values.namespace(namespace))
        if container is not None:
            _values.container(container)
        _values.optional_count(tail, "tail")
        _values.optional_count(max_bytes, "max_bytes")
        _values.boolean(previous, "previous")
        if since is not None:
            _values.instance(since, datetime.datetime, "since")
        query = {
            "container": container or "",
            "timestamps": "true",
            "sinceTime": log_since(since) if since is not None else "",
            "tailLines": str(tail) if tail is not None else "",
            "limitBytes": str(max_bytes) if max_bytes is not None else "",
            "previous": "true" if previous else "",
        }
        try:
            data, truncated = self._api.pod_log(Deadline(), namespace, pod, {k: v for k, v in query.items() if v})
        except StatusError as e:
            if is_not_found(e) and self.get("v1", "Pod", pod, namespace) is None:
                return None
            if e.code == 400 and any(m in str(e) for m in LOG_NOT_THERE):
                return None
            raise
        if truncated:
            data = data[: data.rfind(b"\n") + 1]  # the limit cut the last line
        lines, _ = log_lines([data.decode(errors="replace")])
        return Items(lines, truncated)

    def list(
        self,
        api_version: str,
        kind: str,
        namespace: str | None = None,
        all_namespaces: bool = False,
        label_selector: str | None = None,
        field_selector: str | None = None,
        limit: int | None = None,
    ) -> Items[dict[str, Any]]:
        """The objects of a kind, in one namespace or in all namespaces. With limit, the API sends at most
        limit objects: the first page of the list. The call does not read the other pages. Without limit,
        the list holds each object.

        Returns:
            The objects, as Items. The list is empty if there is none, also if the namespace does not
            exist. .truncated is True if the limit cut the list: the API has more objects.

        Raises:
            Refused: Limits.kinds does not have the kind. Nothing is sent.
            InvalidValue: an apiVersion, a kind or a namespace has a wrong form, a selector is "" or has a
                lone surrogate, limit is less than 1, or the call gives a namespace and all_namespaces=True.
                Nothing is sent.
            TypeError: a namespace or a selector is not a str, limit is not an int, or all_namespaces is
                not a bool. Nothing is sent.
            KubeError: the API does not know the kind, or refuses the call (a StatusError with .code).
            JSONError: the answer of the API is not a JSON object, or it has no list of items.
            Unreachable: the API does not answer.
            WaitTimeout: the API does not answer in 60 s (at most Limits.max_seconds)."""
        return self._list(api_version, kind, namespace, all_namespaces, label_selector, field_selector, limit)

    def _list(
        self,
        api_version: str,
        kind: str,
        namespace: str | None = None,
        all_namespaces: bool = False,
        label_selector: str | None = None,
        field_selector: str | None = None,
        limit: int | None = None,
        deadline: Deadline | None = None,
    ) -> Items[dict[str, Any]]:
        """List objects with an optional Deadline. Returns the Items. Raises InvalidValue and the other errors
        of list()."""
        _values.collection_ref(api_version, kind, namespace)
        _values.boolean(all_namespaces, "all_namespaces")
        if all_namespaces and namespace is not None:
            raise InvalidValue(f"{kind}: give a namespace ({namespace!r}) or all_namespaces=True, not both")
        for selector, what in ((label_selector, "label_selector"), (field_selector, "field_selector")):
            found = _values.optional_filter(selector, what)
            if found is not None:
                _values.no_surrogate(found, what)
        _values.optional_count(limit, "limit")
        opts = ListOptions(
            api_version, kind, namespace or "", all_namespaces, label_selector or "", field_selector or "", limit or 0
        )
        return self._api.list(deadline or Deadline(), opts)

    def pod(self, namespace: str, name: str, raw: bool = False) -> Pod | None:
        """One pod, by its namespace and its name.
        raw=True: .raw holds the API object. Else .raw is None.

        Returns:
            The Pod, or None if it does not exist or its namespace does not exist.

        Raises:
            Refused: Limits.kinds does not have the kind. Nothing is sent.
            InvalidValue: the namespace or the name has a wrong form.
            TypeError: the namespace or the name is not a str, or raw is not a bool.
            KubeError: the API does not know the kind, or refuses the call (a StatusError with .code).
            JSONError: the answer of the API is not a JSON object, or a field has a wrong type.
            Unreachable: the API does not answer.
            WaitTimeout: the API does not answer in 60 s (at most Limits.max_seconds)."""
        _values.namespace(namespace)
        _values.boolean(raw, "raw")
        obj = self.get("v1", "Pod", name, namespace=namespace)
        return Pod.from_raw(obj, raw) if obj is not None else None

    def pods(
        self,
        namespace: str | None = None,
        label_selector: str | None = None,
        node: "Node | str | None" = None,
        name: str | None = None,
        limit: int | None = None,
        raw: bool = False,
    ) -> Items[Pod]:
        """The pods by namespace (None: all namespaces), label selector, node, and name regexp. With limit,
        the API sends at most limit pods: the first page of the list. The name regexp then selects from
        this page.
        raw=True: .raw holds the API object. Else .raw is None.

        Returns:
            The pods, as Items. The list is empty if no pod matches. .truncated is True if the limit cut
            the list of the API, as in list().

        Raises:
            Refused: Limits.kinds does not have the kind Pod. Nothing is sent.
            InvalidValue: the namespace or the node name has a wrong form, the label selector has a lone
                surrogate, `name` is not a valid regexp, the node, the label selector or `name` is "", or
                limit is less than 1.
            TypeError: the node is not a Node or a str, the namespace, the label selector or `name` is not
                a str, limit is not an int, or raw is not a bool.
            KubeError: the API does not know the kind, or refuses the call (a StatusError with .code).
            JSONError: the answer of the API is not a JSON object, or a field has a wrong type.
            Unreachable: the API does not answer.
            WaitTimeout: the API does not answer in 60 s (at most Limits.max_seconds)."""
        return self._pods(namespace, label_selector, node, name, limit, raw)

    def _pods(
        self,
        namespace: str | None = None,
        label_selector: str | None = None,
        node: "Node | str | None" = None,
        name: str | None = None,
        limit: int | None = None,
        raw: bool = False,
        deadline: Deadline | None = None,
    ) -> Items[Pod]:
        """List pods with an optional Deadline. Returns the Items[Pod]. Raises InvalidValue and the other
        errors of pods()."""
        name = _values.optional_filter(name, "name")
        _values.boolean(raw, "raw")
        try:
            pattern = re.compile(name) if name is not None else None
        except re.error as e:
            raise InvalidValue(f"pods(name={name!r}): not a valid regexp: {e}") from e
        fields = node_selector(node) if node is not None else None
        objs = self._list(
            "v1",
            "Pod",
            namespace=namespace,
            all_namespaces=namespace is None,
            label_selector=label_selector,
            field_selector=fields,
            limit=limit,
            deadline=deadline,
        )
        pods = [Pod.from_raw(i, raw) for i in objs]
        if pattern is not None:
            pods = [p for p in pods if pattern.search(p.name)]
        return Items(pods, objs.truncated)

    def running_pods(
        self,
        namespace: str | None = None,
        label_selector: str | None = None,
        node: "Node | str | None" = None,
        name: str | None = None,
        limit: int | None = None,
        raw: bool = False,
    ) -> Items[Pod]:
        """The pods() that run: the phase is Running, each container is ready, and the pod has no
        deletionTimestamp. With limit: the first `limit` pods that the API sends, then the running ones of these. Thus
        the result can have fewer running pods than the cluster has, and .truncated tells it.
        raw=True: .raw holds the API object. Else .raw is None.

        Returns:
            The running pods, as Items. The list is empty if no pod matches. .truncated is as in pods().

        Raises:
            Refused: Limits.kinds does not have the kind Pod. Nothing is sent.
            InvalidValue: the namespace or the node name has a wrong form, the label selector has a lone
                surrogate, `name` is not a valid regexp, the node, the label selector or `name` is "", or
                limit is less than 1.
            TypeError: the node is not a Node or a str, the namespace, the label selector or `name` is not
                a str, limit is not an int, or raw is not a bool.
            KubeError: the API does not know the kind, or refuses the call (a StatusError with .code).
            JSONError: the answer of the API is not a JSON object, or a field has a wrong type.
            Unreachable: the API does not answer.
            WaitTimeout: the API does not answer in 60 s (at most Limits.max_seconds)."""
        pods = self.pods(namespace, label_selector, node, name, limit=limit, raw=raw)
        return Items((p for p in pods if p.running), pods.truncated)

    def create_namespace(self, name: str, labels: Mapping[str, str] | None = None) -> Handle:
        """Create the namespace `name` (apply).

        Returns:
            A Handle, as apply() gives. If this call made the namespace, its undo() deletes the namespace
            and all objects in it, and waits up to 600 s until it is gone. If the namespace existed, its
            undo() applies the old namespace again (for example its old labels).

        Raises:
            InvalidValue: the name is not a namespace name (a DNS label). Nothing is sent.
            TypeError: the name is not a str, or labels is not a mapping of str to str. Nothing is sent.
            KubeError: the API does not know the kind, or refuses the call (a StatusError with .code).
            JSONError: the answer of the API is not a JSON object.
            Unreachable: the API does not answer.
            Refused: Limits.read_only is True (the first check), or Limits.kinds does not have the kind.
                Nothing is sent.
            WaitTimeout: the API does not answer in 60 s (at most Limits.max_seconds)."""
        refuse_write(self._api.limits, f"Namespace/{name}", "create_namespace()")
        _values.namespace(name)
        metadata: dict[str, Any] = {"name": name}
        if labels is not None:
            metadata["labels"] = _values.label_map(labels, "labels")
        return self.apply({"apiVersion": "v1", "kind": "Namespace", "metadata": metadata})

    def set_labels(
        self,
        api_version: str,
        kind: str,
        name: str,
        labels: Mapping[str, str | None],
        namespace: str | None = None,
        ignore_not_found: bool = False,
    ) -> Handle:
        """Set labels on an object. None removes a label. For example:
        api.k8s.set_labels("v1", "Node", "beelink", {"lab/flannel": None}).

        Returns:
            A Handle. Its undo() sets the old values again with a merge patch. It raises KubeNotFound if
            the object is gone, and the other errors of Handle.undo(). With ignore_not_found=True and no
            object, a Handle whose undo() does nothing.

        Raises:
            InvalidValue: an apiVersion, a kind, a name or a namespace has a wrong form.
            TypeError: a part is not a str, the name is None, the labels are not a mapping of str to str or
                None, or ignore_not_found is not a bool. Nothing is sent.
            KubeNotFound: the object does not exist. ignore_not_found=True skips only this error.
            KubeError: the API does not know the kind, or refuses the call (a StatusError with .code).
            JSONError: the answer of the API is not a JSON object.
            Unreachable: the API does not answer.
            Refused: Limits.read_only is True (the first check), or Limits.kinds does not have the kind.
                Nothing is sent.
            WaitTimeout: the API does not answer in 60 s (at most Limits.max_seconds)."""
        refuse_write(self._api.limits, str(Ref(api_version, kind, name, namespace or "")), "set_labels()")
        patch = {"metadata": {"labels": _values.label_map(labels, "labels", removable=True)}}
        return self.patch(api_version, kind, name, patch, namespace=namespace, ignore_not_found=ignore_not_found)

    def set_annotations(
        self,
        api_version: str,
        kind: str,
        name: str,
        annotations: Mapping[str, str | None],
        namespace: str | None = None,
        ignore_not_found: bool = False,
    ) -> Handle:
        """Set annotations on an object, as set_labels() sets labels.

        Returns:
            A Handle. Its undo() sets the old values again with a merge patch. It raises KubeNotFound if
            the object is gone, and the other errors of Handle.undo(). With ignore_not_found=True and no
            object, a Handle whose undo() does nothing.

        Raises:
            InvalidValue: an apiVersion, a kind, a name or a namespace has a wrong form.
            TypeError: a part is not a str, the name is None, the labels are not a mapping of str to str or
                None, or ignore_not_found is not a bool. Nothing is sent.
            KubeNotFound: the object does not exist. ignore_not_found=True skips only this error.
            KubeError: the API does not know the kind, or refuses the call (a StatusError with .code).
            JSONError: the answer of the API is not a JSON object.
            Unreachable: the API does not answer.
            Refused: Limits.read_only is True (the first check), or Limits.kinds does not have the kind.
                Nothing is sent.
            WaitTimeout: the API does not answer in 60 s (at most Limits.max_seconds)."""
        refuse_write(self._api.limits, str(Ref(api_version, kind, name, namespace or "")), "set_annotations()")
        patch = {"metadata": {"annotations": _values.label_map(annotations, "annotations", removable=True)}}
        return self.patch(api_version, kind, name, patch, namespace=namespace, ignore_not_found=ignore_not_found)

    def patch(
        self,
        api_version: str,
        kind: str,
        name: str,
        patch: Mapping[str, Any],
        namespace: str | None = None,
        type: str = "merge",
        ignore_not_found: bool = False,
    ) -> Handle:
        """Patch an object (type "merge" or "strategic"). With ignore_not_found=True, an object that does not
        exist is not an error: the call changes nothing. It reads the object before the patch, for the
        undo. A JSON patch (type "json") is refused, because it cannot be undone.

        Returns:
            A Handle. Its undo() sets the old values of the changed keys again, with a merge patch. It
            raises KubeNotFound if the object is gone, and the other errors of Handle.undo(). With
            ignore_not_found=True and no object, a Handle whose undo() does nothing.

        Raises:
            InvalidValue: a reference has a wrong form, the type is "json" or another value, or the patch
                has a value that is not JSON. Nothing is sent.
            TypeError: a part of the reference is not a str, the name is None, the patch is not a mapping, or
                ignore_not_found is not a bool. Nothing is sent.
            KubeNotFound: the object does not exist. ignore_not_found=True skips only this error.
            KubeError: the API does not know the kind, or refuses the call (a StatusError with .code).
            JSONError: the answer of the API is not a JSON object.
            Unreachable: the API does not answer.
            Refused: Limits.read_only is True (the first check), or Limits.kinds does not have the kind.
                Nothing is sent.
            WaitTimeout: the API does not answer in 60 s (at most Limits.max_seconds)."""
        refuse_write(self._api.limits, str(Ref(api_version, kind, name, namespace or "")), "patch()")
        if type == "json":
            raise InvalidValue('a JSON patch cannot be undone; use type="merge" or "strategic"')
        _values.object_ref(api_version, kind, name, namespace)
        _values.one_of(type, ("merge", "strategic"), "patch type")
        _values.boolean(ignore_not_found, "ignore_not_found")
        body = plain(_values.mapping(patch, "patch"))
        return self._patch(Ref(api_version, kind, name, namespace or ""), type, body, ignore_not_found)

    def _patch(
        self,
        ref: Ref,
        type: str,
        body: dict[str, Any],
        ignore_not_found: bool,
        same: Callable[[dict[str, Any]], bool] = lambda _: False,
    ) -> Handle:
        """Read the object, then patch it, unless same(old object) is True. Returns the Handle that sets the
        old values with a merge patch, or a Handle that does nothing if same() is True, or if the object does
        not exist and ignore_not_found is True. Raises KubeNotFound if the object does not exist, and each
        error of the API."""
        old = self._api.get(Deadline(), ref)
        try:
            if old is None:
                raise KubeNotFound(404, "NotFound", f"patch {ref}: the object does not exist")
            if same(old):
                return Handle()
            self._api.patch(Deadline(), ref, type, body)
        except KubeNotFound:
            if ignore_not_found:
                return Handle()
            raise
        return Handle(lambda: self._api.patch(Deadline(), ref, "merge", inverse_merge(old, body)))

    def delete(
        self,
        api_version: str,
        kind: str,
        name: str,
        namespace: str | None = None,
        wait: Duration = 0,
        ignore_not_found: bool = False,
    ) -> None:
        """Delete the object, with foreground propagation. With wait, wait until it is gone: an API error
        during the wait does not stop the wait. With ignore_not_found=True, an object that does not exist
        is not an error, as kubectl delete --ignore-not-found: the call does nothing. A cleanup uses it.

        Raises:
            InvalidValue: an apiVersion, a kind, a name, a namespace or `wait` has a wrong form.
            TypeError: a part is not a str, the name is None, `wait` is not a str or a number, or
                ignore_not_found is not a bool. Nothing is sent.
            KubeNotFound: the object does not exist. ignore_not_found=True skips only this error.
            KubeError: the API does not know the kind, or refuses the delete (a StatusError with .code).
            JSONError: the answer of the API is not a JSON object.
            Unreachable: the API does not answer.
            Refused: Limits.read_only is True (the first check), or Limits.kinds does not have the kind.
                Nothing is sent.
            WaitTimeout: the API does not answer in 60 s (at most Limits.max_seconds), or the object is
                still there after `wait`."""
        refuse_write(self._api.limits, str(Ref(api_version, kind, name, namespace or "")), "delete()")
        _values.object_ref(api_version, kind, name, namespace)
        _values.boolean(ignore_not_found, "ignore_not_found")
        limit = seconds(wait)
        try:
            self._api.delete(Deadline(), Ref(api_version, kind, name, namespace or ""), limit, log.info)
        except KubeNotFound:
            if not ignore_not_found:
                raise

    def scale(
        self, kind: ScaleKind, name: str, namespace: str, replicas: int, ignore_not_found: bool = False
    ) -> Handle:
        """Set the replicas of a Deployment, StatefulSet or ReplicaSet. It reads the object first. If
        spec.replicas is the given count, nothing changes.

        Returns:
            A Handle. Its undo() sets the old count again with a merge patch. It raises KubeNotFound if
            the object is gone, and the other errors of Handle.undo(). With the same count, or with
            ignore_not_found=True and no object, a Handle whose undo() does nothing.

        Raises:
            InvalidValue: another kind, a negative count, or a name or namespace of a wrong form.
            TypeError: the name or the namespace is not a str, replicas is not an int, or ignore_not_found
                is not a bool. Nothing is sent.
            KubeNotFound: the object does not exist. ignore_not_found=True skips only this error.
            KubeError: the API does not know the kind, or refuses the call (a StatusError with .code).
            JSONError: the answer of the API is not a JSON object.
            Unreachable: the API does not answer.
            Refused: Limits.read_only is True (the first check), or Limits.kinds does not have the kind.
                Nothing is sent.
            WaitTimeout: the API does not answer in 60 s (at most Limits.max_seconds)."""
        refuse_write(self._api.limits, str(Ref("apps/v1", kind, name, namespace)), "scale()")
        _values.one_of(kind, get_args(ScaleKind), "kind that scale() changes")
        _values.namespace(namespace)
        _values.count(replicas, "replicas", minimum=0)
        _values.object_ref("apps/v1", kind, name, namespace)
        _values.boolean(ignore_not_found, "ignore_not_found")
        ref = Ref("apps/v1", kind, name, namespace)
        patch = {"spec": {"replicas": replicas}}
        return self._patch(ref, "merge", patch, ignore_not_found, lambda o: dig(o, "spec", "replicas") == replicas)

    def rollout_restart(self, kind: RestartKind, name: str, namespace: str, ignore_not_found: bool = False) -> None:
        """Do what `kubectl rollout restart` does: put a time stamp on the pod template. Then the controller
        replaces each pod. A restart has no undo. With ignore_not_found=True and no object, the call does
        nothing.

        Raises:
            InvalidValue: another kind, or a name or namespace of a wrong form.
            TypeError: the name or the namespace is not a str, or ignore_not_found is not a bool. Nothing is
                sent.
            KubeNotFound: the object does not exist. ignore_not_found=True skips only this error.
            KubeError: the API does not know the kind, or refuses the call (a StatusError with .code).
            JSONError: the answer of the API is not a JSON object.
            Unreachable: the API does not answer.
            Refused: Limits.read_only is True (the first check), or Limits.kinds does not have the kind.
                Nothing is sent.
            WaitTimeout: the API does not answer in 60 s (at most Limits.max_seconds)."""
        refuse_write(self._api.limits, str(Ref("apps/v1", kind, name, namespace)), "rollout_restart()")
        _values.one_of(kind, get_args(RestartKind), "kind that rollout_restart() restarts")
        _values.namespace(namespace)
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        patch = {"spec": {"template": {"metadata": {"annotations": {"kubectl.kubernetes.io/restartedAt": stamp}}}}}
        self.patch(
            "apps/v1", kind, name, patch, namespace=namespace, type="strategic", ignore_not_found=ignore_not_found
        )

    def node(self, node: "Node | str", raw: bool = False) -> K8sNode | None:
        """The Node object of a node in the API.
        raw=True: .raw holds the API object. Else .raw is None.

        Returns:
            The K8sNode, or None if the node is not in the API.

        Raises:
            Refused: Limits.kinds does not have the kind. Nothing is sent.
            InvalidValue: the node name is not a DNS subdomain. Nothing is sent.
            TypeError: the node is not a Node or a str, or raw is not a bool. Nothing is sent.
            KubeError: the API does not know the kind, or refuses the call (a StatusError with .code).
            JSONError: the answer of the API is not a JSON object, or a field has a wrong type.
            Unreachable: the API does not answer.
            WaitTimeout: the API does not answer in 60 s (at most Limits.max_seconds)."""
        return self._node(node, raw)

    def _node(self, node: "Node | str", raw: bool = False, deadline: Deadline | None = None) -> K8sNode | None:
        """Read one Node with an optional Deadline. Returns the K8sNode or None. Raises the errors of
        node()."""
        name = _values.node_name(name_of(node))
        _values.boolean(raw, "raw")
        obj = self._get("v1", "Node", name, deadline=deadline)
        return K8sNode.from_raw(obj, raw) if obj is not None else None

    def usage(self, node: "Node | str", raw: bool = False) -> NodeUsage | None:
        """The resource use of a node and of its pods: the CPU, the memory, the root filesystem and the
        network. The kubelet measures it. The method reads the stats summary of the kubelet through the API
        server: the fixed request GET /api/v1/nodes/<node>/proxy/stats/summary.
        - The caller gives only the node. The path is fixed.
        - It needs no metrics-server. It works with each Kubernetes version since 1.23.
        - Limits.read_only allows this one proxy request. Limits.kinds must have the kind Node.
        raw=True: .raw holds the summary as the kubelet sent it (it can be large). Else .raw is None.

        Returns:
            The NodeUsage, or None if the node is not in the API: the API answers 404, and a second read
            finds no Node object.

        Raises:
            Refused: Limits.kinds does not have the kind Node. Nothing is sent.
            InvalidValue: the node name is not a DNS subdomain, for example it has a ":".
            TypeError: the node is not a Node or a str, or raw is not a bool. Nothing is sent.
            KubeNotFound: the API answers 404, but the node exists.
            KubeError: the API does not know the kind, or refuses the call (a StatusError with .code), for
                example 503 when the kubelet does not answer.
            JSONError: the answer is not a JSON object, or a field has a wrong type.
            Unreachable: the API does not answer.
            WaitTimeout: the API does not answer in 60 s (at most Limits.max_seconds)."""
        name = _values.node_name(name_of(node))
        _values.boolean(raw, "raw")
        found = self._node_proxy(name, NODE_STATS)
        return NodeUsage.from_raw(found, raw) if found is not None else None

    def kubelet_config(self, node: "Node | str", raw: bool = False) -> KubeletConfig | None:
        """The configuration that the kubelet of a node uses now: the cgroup driver, the pod limit, the
        eviction thresholds, the reserved resources, the log rotation, the DNS, the feature gates and more.
        The method reads it through the API server: the fixed request GET
        /api/v1/nodes/<node>/proxy/configz.
        - The caller gives only the node. The path is fixed.
        - It works with each Kubernetes version since 1.23.
        - Limits.read_only allows this one proxy request. Limits.kinds must have the kind Node.
        raw=True: .raw holds the answer of the kubelet: all its fields. Else .raw is None.

        Returns:
            The KubeletConfig, or None if the node is not in the API: the API answers 404, and a second
            read finds no Node object.

        Raises:
            Refused: Limits.kinds does not have the kind Node. Nothing is sent.
            InvalidValue: the node name is not a DNS subdomain, for example it has a ":".
            TypeError: the node is not a Node or a str, or raw is not a bool. Nothing is sent.
            KubeNotFound: the API answers 404, but the node exists.
            KubeError: the API does not know the kind, or refuses the call (a StatusError with .code), for
                example 503 when the kubelet does not answer.
            JSONError: the answer is not a JSON object, or a field has a wrong type.
            Unreachable: the API does not answer.
            WaitTimeout: the API does not answer in 60 s (at most Limits.max_seconds)."""
        name = _values.node_name(name_of(node))
        _values.boolean(raw, "raw")
        found = self._node_proxy(name, NODE_CONFIGZ)
        return KubeletConfig.from_raw(name, found, raw) if found is not None else None

    def _node_proxy(self, name: str, path: str) -> dict[str, Any] | None:
        """Returns the answer of the kubelet of the node for a path of NODE_PROXY_PATHS, or None if the API
        answers 404 and the node is not in the API. Raises the errors of usage()."""
        try:
            return self._api.node_proxy(Deadline(), name, path)
        except KubeNotFound:
            if self.get("v1", "Node", name) is None:
                return None
            raise

    def nodes(self, limit: int | None = None, raw: bool = False) -> Items[K8sNode]:
        """The Node objects of each node in the API. With limit, the API sends at most limit nodes: the
        first page of the list.
        raw=True: .raw holds the API object. Else .raw is None.

        Returns:
            The K8sNode of each node, as Items. The list is empty if the API has no node. .truncated is
            as in list().

        Raises:
            Refused: Limits.kinds does not have the kind. Nothing is sent.
            InvalidValue: limit is less than 1.
            TypeError: limit is not an int, or raw is not a bool. Nothing is sent.
            KubeError: the API does not know the kind, or refuses the call (a StatusError with .code).
            JSONError: the answer of the API is not a JSON object, or a field has a wrong type.
            Unreachable: the API does not answer.
            WaitTimeout: the API does not answer in 60 s (at most Limits.max_seconds)."""
        _values.boolean(raw, "raw")
        objs = self.list("v1", "Node", limit=limit)
        return Items((K8sNode.from_raw(o, raw) for o in objs), objs.truncated)

    def cordon(self, node: "Node | str", ignore_not_found: bool = False) -> Handle:
        """Stop new pods on the node (spec.unschedulable). It reads the Node first. A node that is cordoned
        already does not change.

        Returns:
            A Handle. Its undo() sets the old value of spec.unschedulable again with a merge patch. It
            raises KubeNotFound if the node is gone from the API, and the other errors of Handle.undo().
            For a node that is cordoned already, or with ignore_not_found=True and no node in the API, a
            Handle whose undo() does nothing.

        Raises:
            InvalidValue: the node name is not a DNS subdomain. Nothing is sent.
            TypeError: the node is not a Node or a str, or ignore_not_found is not a bool. Nothing is sent.
            KubeNotFound: the node is not in the API. ignore_not_found=True skips only this error.
            KubeError: the API does not know the kind, or refuses the call (a StatusError with .code).
            JSONError: the answer of the API is not a JSON object.
            Unreachable: the API does not answer.
            Refused: Limits.read_only is True (the first check), or Limits.kinds does not have the kind.
                Nothing is sent.
            WaitTimeout: the API does not answer in 60 s (at most Limits.max_seconds)."""
        refuse_write(self._api.limits, f"Node/{getattr(node, 'name', node)}", "cordon()")
        return self._set_unschedulable(node, True, ignore_not_found)

    def uncordon(self, node: "Node | str", ignore_not_found: bool = False) -> Handle:
        """Let new pods run on the node again. It reads the Node first. A node that is not cordoned does not
        change. Thus a cleanup can call it in each case.

        Returns:
            A Handle. Its undo() sets the old value of spec.unschedulable again with a merge patch. It
            raises KubeNotFound if the node is gone from the API, and the other errors of Handle.undo().
            For a node that is not cordoned, or with ignore_not_found=True and no node in the API, a Handle
            whose undo() does nothing.

        Raises:
            InvalidValue: the node name is not a DNS subdomain. Nothing is sent.
            TypeError: the node is not a Node or a str, or ignore_not_found is not a bool. Nothing is sent.
            KubeNotFound: the node is not in the API. ignore_not_found=True skips only this error.
            KubeError: the API does not know the kind, or refuses the call (a StatusError with .code).
            JSONError: the answer of the API is not a JSON object.
            Unreachable: the API does not answer.
            Refused: Limits.read_only is True (the first check), or Limits.kinds does not have the kind.
                Nothing is sent.
            WaitTimeout: the API does not answer in 60 s (at most Limits.max_seconds)."""
        refuse_write(self._api.limits, f"Node/{getattr(node, 'name', node)}", "uncordon()")
        return self._set_unschedulable(node, False, ignore_not_found)

    def _set_unschedulable(self, node: "Node | str", value: bool, ignore_not_found: bool) -> Handle:
        """Set spec.unschedulable of the node to value, unless it has the value (no field is False). Returns
        the Handle of _patch(). Raises the errors of cordon()."""
        name = _values.node_name(name_of(node))
        _values.boolean(ignore_not_found, "ignore_not_found")
        patch = {"spec": {"unschedulable": value}}
        ref = Ref("v1", "Node", name, "")
        return self._patch(
            ref, "merge", patch, ignore_not_found, lambda o: bool(dig(o, "spec", "unschedulable")) == value
        )

    def service_endpoints(self, namespace: str, name: str, raw: bool = False) -> ServiceEndpoints | None:
        """A Service and the endpoints of its EndpointSlices: the addresses with their conditions, nodes,
        pods and ports. The method reads the Service (v1), then lists the EndpointSlices
        (discovery.k8s.io/v1, since Kubernetes 1.21) with the label kubernetes.io/service-name=<name>.
        Limits.kinds must have the kinds Service and EndpointSlice.
        raw=True: .raw holds the Service and the slices. Else .raw is None.

        Returns:
            The ServiceEndpoints, or None if the Service does not exist. endpoints is empty if the
            Service has no endpoints.

        Raises:
            Refused: Limits.kinds does not have Service or EndpointSlice. Nothing is sent.
            InvalidValue: the namespace or the name has a wrong form. The name must be a DNS label.
            TypeError: the namespace or the name is not a str, or raw is not a bool.
            KubeError: the API does not know the kind, or refuses the call (a StatusError with .code).
            JSONError: the answer of the API is not a JSON object, or a field has a wrong type.
            Unreachable: the API does not answer.
            WaitTimeout: the API does not answer in 60 s (at most Limits.max_seconds)."""
        _values.namespace(namespace)
        _values.service_name(name)
        _values.boolean(raw, "raw")
        refuse_kind(self._api.limits, "Service")
        refuse_kind(self._api.limits, "EndpointSlice")
        service = self.get("v1", "Service", name, namespace=namespace)
        if service is None:
            return None
        slices = self.list(
            "discovery.k8s.io/v1", "EndpointSlice", namespace=namespace, label_selector=f"{SERVICE_NAME_LABEL}={name}"
        )
        return ServiceEndpoints.from_raw(service, slices, raw)

    def workload(self, kind: RestartKind, name: str, namespace: str, raw: bool = False) -> Workload | None:
        """A Deployment, StatefulSet or DaemonSet (apps/v1).
        raw=True: .raw holds the API object. Else .raw is None.

        Returns:
            The Workload, or None if it does not exist.

        Raises:
            Refused: Limits.kinds does not have the kind. Nothing is sent.
            InvalidValue: another kind, or a name or namespace of a wrong form.
            TypeError: the name or the namespace is not a str, or raw is not a bool.
            KubeError: the API does not know the kind, or refuses the call (a StatusError with .code).
            JSONError: the answer of the API is not a JSON object, or a field has a wrong type.
            Unreachable: the API does not answer.
            WaitTimeout: the API does not answer in 60 s (at most Limits.max_seconds)."""
        _values.one_of(kind, get_args(RestartKind), "kind of workload")
        _values.namespace(namespace)
        _values.boolean(raw, "raw")
        obj = self.get("apps/v1", kind, name, namespace=namespace)
        return Workload.from_raw(obj, raw) if obj is not None else None

    def workloads(
        self,
        kind: RestartKind,
        namespace: str | None = None,
        label_selector: str | None = None,
        limit: int | None = None,
        raw: bool = False,
    ) -> Items[Workload]:
        """The Deployments, StatefulSets or DaemonSets (apps/v1) by namespace (None: all namespaces) and label
        selector. With limit, the API sends at most limit workloads: the first page of the list.
        raw=True: .raw holds the API object. Else .raw is None.

        Returns:
            The workloads, as Items. The list is empty if none matches. .truncated is as in list().

        Raises:
            Refused: Limits.kinds does not have the kind. Nothing is sent.
            InvalidValue: another kind, a namespace of a wrong form, the label selector is "", or limit is
                less than 1.
            TypeError: the namespace or the label selector is not a str, limit is not an int, or raw is not
                a bool.
            KubeError: the API does not know the kind, or refuses the call (a StatusError with .code).
            JSONError: the answer of the API is not a JSON object, or a field has a wrong type.
            Unreachable: the API does not answer.
            WaitTimeout: the API does not answer in 60 s (at most Limits.max_seconds)."""
        _values.one_of(kind, get_args(RestartKind), "kind of workload")
        _values.boolean(raw, "raw")
        objs = self.list(
            "apps/v1",
            kind,
            namespace=namespace,
            all_namespaces=namespace is None,
            label_selector=label_selector,
            limit=limit,
        )
        return Items((Workload.from_raw(o, raw) for o in objs), objs.truncated)

    def events(
        self,
        namespace: str | None = None,
        object_name: str | None = None,
        warnings_only: bool = False,
        limit: int | None = None,
        raw: bool = False,
    ) -> Items[Event]:
        """The events, oldest first. namespace None: all namespaces. object_name: only the events of that
        object. warnings_only: only the events of type Warning. With limit, the API sends at most limit
        events: the first page of the list, in the order of the API, not the oldest. The method then sorts
        this page.
        raw=True: .raw holds the API object. Else .raw is None.

        Returns:
            The events, as Items. The list is empty if none matches. .truncated is as in list().

        Raises:
            Refused: Limits.kinds does not have the kind. Nothing is sent.
            InvalidValue: the namespace or the object name has a wrong form (also ""), or limit is less than
                1.
            TypeError: the namespace or the object name is not a str, limit is not an int, or
                warnings_only or raw is not a bool.
            KubeError: the API does not know the kind, or refuses the call (a StatusError with .code).
            JSONError: the answer of the API is not a JSON object, or a field has a wrong type.
            Unreachable: the API does not answer.
            WaitTimeout: the API does not answer in 60 s (at most Limits.max_seconds)."""
        selectors = []
        involved = _values.optional_filter(object_name, "object_name")
        if involved is not None:
            selectors.append(f"involvedObject.name={_values.selector_value(involved)}")
        _values.boolean(raw, "raw")
        if _values.boolean(warnings_only, "warnings_only"):
            selectors.append("type=Warning")
        objs = self.list(
            "v1",
            "Event",
            namespace=namespace,
            all_namespaces=namespace is None,
            field_selector=",".join(selectors) or None,
            limit=limit,
        )
        return Items(sorted((Event.from_raw(o, raw) for o in objs), key=lambda e: e.time), objs.truncated)
