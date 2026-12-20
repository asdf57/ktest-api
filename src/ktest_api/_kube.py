"""The Kubernetes client of ktest-api: apply, get, list, patch and delete for each kind, and the
node and pod reads that the waits need. The official kubernetes package reads the kubeconfig and
sends the requests: certificates, tokens, exec plugins and TLS. This module adds API discovery from
kind to resource (in memory, for each client), server-side apply and the errors of ktest-api."""

import builtins
import copy
import json
import threading
import time
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, override

import urllib3
import yaml
from kubernetes import config as kube_config
from kubernetes.client.exceptions import ApiException
from kubernetes.config.config_exception import ConfigException

from ._progress import PROGRESS_EVERY, progress_line
from ._current import KtestError
from ._proc import Context
from ._inventory import Discovered

JSON = dict[str, Any]


class KubeError(KtestError):
    """A Kubernetes API call failed."""


class StatusError(KubeError):
    """An error response of the API. str() is the Status message."""

    def __init__(self, code: int, reason: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.reason = reason


def is_not_found(e: BaseException) -> bool:
    return isinstance(e, StatusError) and (e.reason == "NotFound" or e.code == 404)


@dataclass(frozen=True)
class Ref:
    api_version: str
    kind: str
    name: str
    namespace: str = ""

    @override
    def __str__(self) -> str:
        if not self.namespace:
            return f"{self.kind}/{self.name}"
        return f"{self.kind}/{self.namespace}/{self.name}"

    def to_json(self) -> JSON:
        out: JSON = {"api_version": self.api_version, "kind": self.kind, "name": self.name}
        if self.namespace:
            out["namespace"] = self.namespace
        return out

    @classmethod
    def from_json(cls, raw: JSON) -> "Ref":
        return cls(
            str(raw.get("api_version") or ""),
            str(raw.get("kind") or ""),
            str(raw.get("name") or ""),
            str(raw.get("namespace") or ""),
        )


# --- the client --------------------------------------------------------------------------------


@dataclass
class ListOptions:
    api_version: str
    kind: str
    namespace: str = ""
    all_namespaces: bool = False
    label_selector: str = ""
    field_selector: str = ""


@dataclass
class _Mapping:
    path: str  # /api/v1 or /apis/<group>/<version>
    resource: str
    namespaced: bool


@dataclass
class NodeStatus:
    ready: bool
    boot_id: str
    unschedulable: bool

    def to_json(self) -> JSON:
        return {"ready": self.ready, "boot_id": self.boot_id, "unschedulable": self.unschedulable}


@dataclass
class PodState:
    namespace: str
    name: str
    state: str
    settled: bool

    def to_json(self) -> JSON:
        return {"namespace": self.namespace, "name": self.name, "state": self.state, "settled": self.settled}


class Client:
    def __init__(self, kubeconfig: str, context: str = "") -> None:
        """Raises KubeError if the kubeconfig cannot be read or has no such context."""
        try:
            self._api = kube_config.new_client_from_config(config_file=kubeconfig, context=context or None)
        except (ConfigException, OSError, yaml.YAMLError) as e:
            raise KubeError(f"kubeconfig {kubeconfig}: {e}") from None
        self._api.user_agent = "ktest-api"
        self.host: str = self._api.configuration.host
        self._lock = threading.Lock()
        self._mappings: dict[tuple[str, str], dict[str, _Mapping]] = {}

    # --- transport ---

    def request(
        self,
        ctx: Context,
        method: str,
        path: str,
        query: dict[str, str] | None = None,
        body: Any = None,
        content_type: str = "application/json",
    ) -> Any:
        """Do one API call, with JSON in and out.

        Raises StatusError if the API returns an error. Raises KubeError if the API does not answer."""
        data = self.request_bytes(ctx, method, path, query, body, content_type)
        return json.loads(data) if data else None

    def request_bytes(
        self,
        ctx: Context,
        method: str,
        path: str,
        query: dict[str, str] | None = None,
        body: Any = None,
        content_type: str = "application/json",
    ) -> bytes:
        """Do one API call, and return the body of the response as it is (for example a pod log).
        body is a JSON value: the client encodes it.

        Raises StatusError if the API returns an error. Raises KubeError if the API does not answer."""
        ctx.raise_if_done()
        headers = {"Accept": "application/json, */*"}
        if body is not None:
            headers["Content-Type"] = content_type
        timeout = ctx.remaining()
        try:
            verb, url, sent_headers, sent_body, _ = self._api.param_serialize(
                method,
                path,
                query_params=list((query or {}).items()),
                header_params=headers,
                body=body,
                auth_settings=["BearerToken"],
            )
            resp = self._api.call_api(
                verb,
                url,
                header_params=sent_headers,
                body=sent_body,
                _request_timeout=timeout if timeout is not None else 60.0,
            )
            data = bytes(resp.read())
        except (ApiException, urllib3.exceptions.HTTPError, OSError) as e:
            done = ctx.err()
            raise KubeError(f'{method.title()} "{self.host}{path}": {done if done is not None else e}') from None
        if resp.status >= 400:
            raise _status_error(resp.status, data)
        return data

    # --- discovery ---

    def _resources(self, ctx: Context, api_version: str, reset: bool = False) -> dict[str, _Mapping]:
        group, _, version = api_version.rpartition("/")
        key = (group, version)
        with self._lock:
            if reset:
                self._mappings.pop(key, None)
            cached = self._mappings.get(key)
        if cached is not None:
            return cached
        path = f"/apis/{group}/{version}" if group else f"/api/{version}"
        found: dict[str, _Mapping] = {}
        try:
            listing = self.request(ctx, "GET", path) or {}
        except StatusError as e:
            if e.code != 404:
                raise
            listing = {}
        for r in listing.get("resources") or []:
            name = str(r.get("name") or "")
            if "/" in name:
                continue
            found.setdefault(str(r.get("kind")), _Mapping(path, name, bool(r.get("namespaced"))))
        with self._lock:
            self._mappings[key] = found
        return found

    def _mapping(self, ctx: Context, api_version: str, kind: str, retry: bool = True) -> _Mapping:
        if api_version.count("/") > 1:
            raise KubeError(f"unexpected GroupVersion string: {api_version}")
        found = self._resources(ctx, api_version).get(kind)
        if found is None and retry:
            # The kind can be newer than the cached discovery, for example a CRD that a test applied.
            found = self._resources(ctx, api_version, reset=True).get(kind)
        if found is None:
            raise KubeError(f'no matches for kind "{kind}" in version "{api_version}"')
        return found

    def _url(self, m: _Mapping, namespace: str | None, name: str = "", sub: str = "") -> str:
        url = m.path
        if m.namespaced and namespace is not None:
            url += "/namespaces/" + urllib.parse.quote(namespace or "default", safe="")
        url += f"/{m.resource}"
        if name:
            url += "/" + urllib.parse.quote(name, safe="")
        if sub:
            url += "/" + sub
        return url

    # --- objects ---

    def ref_of(self, ctx: Context, obj: JSON) -> Ref:
        api_version, kind, meta = (
            str(obj.get("apiVersion") or ""),
            str(obj.get("kind") or ""),
            obj.get("metadata") or {},
        )
        m = self._mapping(ctx, api_version, kind)
        namespace = ""
        if m.namespaced:
            namespace = str(meta.get("namespace") or "") or "default"
        return Ref(api_version, kind, str(meta.get("name") or ""), namespace)

    def apply(self, ctx: Context, obj: JSON) -> Ref:
        """Server-side apply one object, as it is."""
        ref = self.ref_of(ctx, obj)
        meta = obj.setdefault("metadata", {})
        if ref.namespace:
            meta["namespace"] = ref.namespace
        else:
            meta.pop("namespace", None)
        m = self._mapping(ctx, ref.api_version, ref.kind)
        try:
            self.request(
                ctx,
                "PATCH",
                self._url(m, ref.namespace, ref.name),
                {"fieldManager": "ktest", "force": "true"},
                obj,
                "application/apply-patch+yaml",
            )
        except KubeError as e:
            raise KubeError(f"apply {ref}: {e}") from None
        return ref

    def get(self, ctx: Context, ref: Ref) -> JSON | None:
        m = self._mapping(ctx, ref.api_version, ref.kind)
        try:
            obj: JSON = self.request(ctx, "GET", self._url(m, ref.namespace, ref.name))
            return obj
        except KubeError as e:
            if is_not_found(e):
                return None
            raise KubeError(f"get {ref}: {e}") from None

    def list(self, ctx: Context, o: ListOptions) -> list[JSON]:
        m = self._mapping(ctx, o.api_version, o.kind, retry=False)
        namespace = None if o.all_namespaces else (o.namespace or "default")
        query = {}
        if o.label_selector:
            query["labelSelector"] = o.label_selector
        if o.field_selector:
            query["fieldSelector"] = o.field_selector
        try:
            listing = self.request(ctx, "GET", self._url(m, namespace), query) or {}
        except KubeError as e:
            raise KubeError(f"list {o.kind}: {e}") from None
        items: list[JSON] = []
        kind = o.kind
        for item in listing.get("items") or []:
            # As in the dynamic client, set apiVersion and kind of each item from the list.
            item.setdefault("apiVersion", listing.get("apiVersion", o.api_version))
            item.setdefault("kind", kind)
            items.append(item)
        return items

    def patch(self, ctx: Context, ref: Ref, patch_type: str, patch: Any) -> None:
        content = {
            "merge": "application/merge-patch+json",
            "strategic": "application/strategic-merge-patch+json",
            "json": "application/json-patch+json",
        }.get(patch_type)
        if content is None:
            raise KubeError(f'patch type must be merge, strategic or json, not "{patch_type}"')
        m = self._mapping(ctx, ref.api_version, ref.kind)
        try:
            self.request(
                ctx,
                "PATCH",
                self._url(m, ref.namespace, ref.name),
                {"fieldManager": "ktest"},
                patch,
                content,
            )
        except KubeError as e:
            raise KubeError(f"patch {ref}: {e}") from None

    def delete(self, ctx: Context, ref: Ref, wait: float, progress: Callable[[str], None] | None = None) -> None:
        """Delete an object. An object that does not exist is not an error. When wait > 0, wait until
        the object is gone. `progress` gets a "still waiting" line each PROGRESS_EVERY seconds.

        Raises KubeError if the object is still present after `wait` seconds."""
        m = self._mapping(ctx, ref.api_version, ref.kind)
        body = {"kind": "DeleteOptions", "apiVersion": "v1", "propagationPolicy": "Foreground"}
        try:
            self.request(ctx, "DELETE", self._url(m, ref.namespace, ref.name), body=body)
        except KubeError as e:
            if is_not_found(e):
                return
            raise KubeError(f"delete {ref}: {e}") from None
        if wait <= 0:
            return
        start = reported = time.monotonic()
        deadline = start + wait
        while True:
            try:
                if self.get(ctx, ref) is None:
                    return
            except KubeError:
                pass
            if time.monotonic() > deadline:
                raise KubeError(f"delete {ref}: still present after {wait:g}s")
            if progress and time.monotonic() - reported >= PROGRESS_EVERY:
                reported = time.monotonic()
                progress(progress_line(f"delete {ref}", reported - start, wait))
            e = ctx.sleep(1)
            if e is not None:
                raise KubeError(str(e))

    # --- typed reads ---

    def discover_nodes(self, ctx: Context) -> builtins.list[Discovered]:
        try:
            listing = self.request(ctx, "GET", "/api/v1/nodes") or {}
        except KubeError as e:
            raise KubeError(f"listing nodes: {e}") from None
        nodes = []
        for n in listing.get("items") or []:
            addresses = [a for a in (n.get("status") or {}).get("addresses") or [] if a.get("address")]
            ip = next((str(a["address"]) for a in addresses if a.get("type") == "InternalIP"), "")
            nodes.append(Discovered(str(n["metadata"]["name"]), ip, [str(a["address"]) for a in addresses]))
        return nodes

    def node_status(self, ctx: Context, name: str) -> NodeStatus:
        n = self.request(ctx, "GET", "/api/v1/nodes/" + urllib.parse.quote(name, safe="")) or {}
        status = n.get("status") or {}
        st = NodeStatus(
            False,
            str((status.get("nodeInfo") or {}).get("bootID") or ""),
            bool((n.get("spec") or {}).get("unschedulable")),
        )
        for cond in status.get("conditions") or []:
            if cond.get("type") == "Ready":
                st.ready = cond.get("status") == "True"
        return st

    def pods_on_node(self, ctx: Context, node: str, namespace: str) -> builtins.list[PodState]:
        path = f"/api/v1/namespaces/{namespace}/pods" if namespace else "/api/v1/pods"
        try:
            listing = self.request(ctx, "GET", path, {"fieldSelector": f"spec.nodeName={node}"}) or {}
        except KubeError as e:
            raise KubeError(f"listing pods on {node}: {e}") from None
        out = []
        for p in listing.get("items") or []:
            state, settled = pod_state(p)
            meta = p.get("metadata") or {}
            out.append(PodState(str(meta.get("namespace") or ""), str(meta.get("name") or ""), state, settled))
        return out

    def server_version(self, ctx: Context) -> str:
        info = self.request(ctx, "GET", "/version") or {}
        return str(info.get("gitVersion") or "")


def pod_state(p: JSON) -> tuple[str, bool]:
    """Returns a short state as in the STATUS column of kubectl, and True if the pod is settled. A
    settled pod is running and ready, or finished, and is not being deleted."""
    meta, status = p.get("metadata") or {}, p.get("status") or {}
    if meta.get("deletionTimestamp"):
        return "Terminating", False
    for s in [*(status.get("initContainerStatuses") or []), *(status.get("containerStatuses") or [])]:
        waiting = (s.get("state") or {}).get("waiting")
        if waiting is not None and waiting.get("reason"):
            return str(waiting["reason"]), False
    phase = str(status.get("phase") or "")
    if phase in ("Succeeded", "Failed"):
        return phase, True
    if phase == "Running":
        for cond in status.get("conditions") or []:
            if cond.get("type") == "Ready" and cond.get("status") == "True":
                return "Running", True
        return "NotReady", False
    return phase, False


def count_states(states: list[PodState]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for s in states:
        counts[s.state] = counts.get(s.state, 0) + 1
    return counts


def format_counts(counts: dict[str, int]) -> str:
    """Returns the counts as text, sorted: "ContainerCreating=3 Running=80"."""
    return " ".join(f"{k}={counts[k]}" for k in sorted(counts))


def _status_error(code: int, data: bytes) -> StatusError:
    try:
        status = json.loads(data)
    except ValueError:
        status = None
    if isinstance(status, dict) and status.get("kind") == "Status":
        return StatusError(code, str(status.get("reason") or ""), str(status.get("message") or ""))
    return StatusError(code, "", f"HTTP {code}: {data.decode(errors='replace').strip()[:200]}")


# --- manifests --------------------------------------------------------------------------------


class _ManifestLoader(yaml.SafeLoader):
    """As safe_load_all, but timestamps stay strings. The API must get them as they are written."""


_ManifestLoader.add_constructor("tag:yaml.org,2002:timestamp", lambda loader, node: loader.construct_scalar(node))


def decode(manifest: str) -> list[JSON]:
    """Returns the objects of a YAML (or JSON) manifest with one or more documents.

    Raises KubeError if the manifest is not valid, or an object has no apiVersion, kind or metadata.name."""
    try:
        docs = list(yaml.load_all(manifest, Loader=_ManifestLoader))  # noqa: S506 - a SafeLoader subclass
    except yaml.YAMLError as e:
        raise KubeError(f"manifest: {e}") from None
    objs: list[JSON] = []
    for doc in docs:
        if doc is None:
            continue
        meta = doc.get("metadata") if isinstance(doc, dict) else None
        if (
            not isinstance(doc, dict)
            or not doc.get("apiVersion")
            or not doc.get("kind")
            or not isinstance(meta, dict)
            or not meta.get("name")
        ):
            raise KubeError("every object needs apiVersion, kind and metadata.name")
        objs.append(doc)
    return objs


SERVER_FIELDS = (
    "resourceVersion",
    "uid",
    "creationTimestamp",
    "generation",
    "managedFields",
    "selfLink",
    "deletionTimestamp",
    "deletionGracePeriodSeconds",
)


def applyable(obj: JSON) -> JSON:
    """Returns a copy of an object from the API that can be applied again: without the status and
    the metadata that the API server sets."""
    out = copy.deepcopy(obj)
    out.pop("status", None)
    meta = out.get("metadata")
    if isinstance(meta, dict):
        for key in SERVER_FIELDS:
            meta.pop(key, None)
    return out
