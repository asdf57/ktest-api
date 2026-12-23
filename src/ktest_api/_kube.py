"""The Kubernetes client of ktest-api: apply, get, list, patch and delete for each kind, and the
node and pod reads that the waits need. The official kubernetes package reads the kubeconfig and
sends the requests: certificates, tokens, exec plugins and TLS. This module adds API discovery from
kind to resource (in memory, for each client), server-side apply and the errors of ktest-api."""

import copy
import json
import threading
import time
import urllib.parse
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any, override

import urllib3
import yaml
from kubernetes import config as kube_config
from kubernetes.client.exceptions import ApiException
from kubernetes.config.config_exception import ConfigException

from ._json import api_object, field_dict, field_list, loads_dict
from ._proc import Deadline
from ._util import PROGRESS_EVERY, progress_line
from .errors import (
    Error,
    InvalidValue,
    JSONError,
    KubeError,
    KubeNotFound,
    Refused,
    StatusError,
    Unreachable,
    WaitTimeout,
)
from .limits import Limits, refuse_kind
from .result import Items, WaitResult

JSON = dict[str, Any]


def is_not_found(e: BaseException) -> bool:
    """Returns True if e is a KubeNotFound (the API answered 404). Raises nothing."""
    return isinstance(e, KubeNotFound)


def _within(e: Error, what: str) -> Error:
    """Returns the same error with `what` before its message. A StatusError keeps its class, code and
    reason. A WaitTimeout is returned as it is. Raises nothing."""
    if isinstance(e, StatusError):
        return type(e)(e.code, e.reason, f"{what}: {e}")
    if isinstance(e, WaitTimeout):
        return e
    return type(e)(f"{what}: {e}")


@dataclass(frozen=True)
class Ref:
    api_version: str
    kind: str
    name: str
    namespace: str = ""

    @override
    def __str__(self) -> str:
        """Returns "Kind/name", or "Kind/namespace/name" for a namespaced object. Raises nothing."""
        if not self.namespace:
            return f"{self.kind}/{self.name}"
        return f"{self.kind}/{self.namespace}/{self.name}"


# --- the client --------------------------------------------------------------------------------


@dataclass(frozen=True)
class ListOptions:
    api_version: str
    kind: str
    namespace: str = ""
    all_namespaces: bool = False
    label_selector: str = ""
    field_selector: str = ""
    limit: int = 0  # 0: all objects; else the API gives at most this many (the first page)


@dataclass(frozen=True)
class _Mapping:
    path: str  # /api/v1 or /apis/<group>/<version>
    resource: str
    namespaced: bool


@dataclass(frozen=True)
class PodState:
    namespace: str
    name: str
    state: str
    settled: bool

    def to_json(self) -> JSON:
        """Returns the fields as a dict, for the state of a wait. Raises nothing."""
        return {"namespace": self.namespace, "name": self.name, "state": self.state, "settled": self.settled}


# The subresources that run a command in a pod or open a connection into the cluster. A GET can
# start them, so a read-only client refuses them.
STREAM_SUBRESOURCES = ("exec", "attach", "portforward", "proxy")

# The proxy paths that a read-only client allows, after /api/v1/nodes/<node>: the stats summary of the
# kubelet (k8s.usage()) and its configuration (k8s.kubelet_config()). The kubelet only reads for them.
NODE_STATS = "proxy/stats/summary"
NODE_CONFIGZ = "proxy/configz"
NODE_PROXY_PATHS = (NODE_STATS, NODE_CONFIGZ)

# The health endpoints of the API server (k8s.health()).
HEALTH_ENDPOINTS = ("readyz", "livez")


def refused_read_only(method: str, path: str) -> bool:
    """The refusal of a read-only client: it refuses a method other than GET, and a GET of a subresource
    in STREAM_SUBRESOURCES. The GET of a path of NODE_PROXY_PATHS of a node is allowed. path has
    no query.

    Returns:
        True if the client must not send the request. Raises nothing."""
    if method != "GET":
        return True
    words = path.strip("/").split("/")
    rest = words[2:] if words[:1] == ["api"] else words[3:]  # after /api/v1 or /apis/<group>/<version>
    if words[:2] == ["api", "v1"] and rest[:1] == ["nodes"] and "/".join(rest[2:]) in NODE_PROXY_PATHS:
        return False  # the stats summary or the configuration of the kubelet of one node
    if rest[:1] == ["proxy"]:
        return True  # the old form: /api/v1/proxy/...
    if rest[:1] == ["namespaces"] and len(rest) > 3:
        rest = rest[2:]  # <resource>/<name>/<subresource> in the namespace
    return len(rest) > 2 and rest[2] in STREAM_SUBRESOURCES


class Client:
    def __init__(self, kubeconfig: str, context: str = "", limits: Limits | None = None) -> None:
        """Read the kubeconfig. Sends no request. The client enforces the limits: with read_only,
        request_bytes() refuses each request that refused_read_only() names; with kinds, _mapping()
        refuses each other kind; with max_seconds, each request ends in max_seconds.
        Raises KubeError if the kubeconfig cannot be read, is not valid, or has no such context."""
        try:
            self._api = kube_config.new_client_from_config(config_file=kubeconfig, context=context or None)
        except (ConfigException, OSError, yaml.YAMLError, TypeError) as e:
            raise KubeError(f"kubeconfig {kubeconfig}: {e}") from e
        self._api.user_agent = "ktest-api"
        self.limits = limits or Limits()
        self.host: str = self._api.configuration.host
        self._lock = threading.Lock()
        self._mappings: dict[tuple[str, str], dict[str, _Mapping]] = {}

    # --- transport ---

    def request(
        self,
        deadline: Deadline,
        method: str,
        path: str,
        query: dict[str, str] | None = None,
        body: Any = None,
        content_type: str = "application/json",
    ) -> JSON:
        """Do one API call, with JSON in and out. Returns the JSON object of the answer. Each answer of the
        API to a JSON request has a body: an empty body is a wrong form.

        Raises Refused before it sends anything if the limits refuse the request. Raises StatusError if the
        API returns an error, KubeNotFound for the code 404. Raises Unreachable if the API does not answer,
        WaitTimeout if the deadline ends, and JSONError if the answer is empty or not a JSON object."""
        data = self.request_bytes(deadline, method, path, query, body, content_type)
        if not data:
            raise JSONError(f"{method} {path}: the answer is empty")
        return loads_dict(data.decode(errors="replace"), f"{method} {path}")

    def request_bytes(
        self,
        deadline: Deadline,
        method: str,
        path: str,
        query: dict[str, str] | None = None,
        body: Any = None,
        content_type: str = "application/json",
    ) -> bytes:
        """Do one API call. Returns the body of the answer as it is (for example a pod log), b"" if
        it has none. body is a JSON value: the client encodes it.

        Raises Refused before it sends anything if the limits are read-only and refused_read_only()
        refuses the request. Raises StatusError if the API answers with a code of 400 or more,
        KubeNotFound for the code 404. Raises Unreachable if the API does not answer (connection, DNS,
        TLS), and WaitTimeout if the deadline ends before or during the call. The deadline is at most
        Limits.max_seconds: each request comes here, so this is the one cap for the API."""
        code, data = self._send(deadline, method, path, query, body, content_type)
        if code >= 400:
            raise _status_error(code, data)
        return data

    def _send(
        self,
        deadline: Deadline,
        method: str,
        path: str,
        query: dict[str, str] | None = None,
        body: Any = None,
        content_type: str = "application/json",
    ) -> tuple[int, bytes]:
        """Do one API call. Returns the HTTP code and the body of the answer, also for an error code.
        Raises Refused, Unreachable and WaitTimeout as request_bytes() does."""
        deadline = deadline.capped(self.limits.max_seconds)
        if self.limits.read_only and refused_read_only(method, path):
            raise Refused(f"{method} {path}: the limits refuse it (read_only)")
        start = time.monotonic()
        if deadline.expired():
            state = "not sent: the time ran out before the request"
            raise WaitTimeout(f'{method.title()} "{self.host}{path}": an answer', WaitResult(False, 0.0, state))
        headers = {"Accept": "application/json, */*"}
        if body is not None:
            headers["Content-Type"] = content_type
        timeout = deadline.remaining()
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
        except ApiException as e:
            if not e.status:
                raise Unreachable(f'{method.title()} "{self.host}{path}": {e}') from e
            return int(e.status), e.body if isinstance(e.body, bytes) else str(e.body or e.reason or "").encode()
        except (urllib3.exceptions.HTTPError, OSError) as e:
            what = f'{method.title()} "{self.host}{path}"'
            is_timeout = (
                deadline.expired()
                or isinstance(e, (TimeoutError, urllib3.exceptions.TimeoutError))
                or (
                    isinstance(e, urllib3.exceptions.MaxRetryError)
                    and isinstance(e.reason, (TimeoutError, urllib3.exceptions.TimeoutError))
                )
            )
            if is_timeout:
                raise WaitTimeout(f"{what}: an answer", WaitResult(False, time.monotonic() - start, str(e))) from e
            raise Unreachable(f"{what}: {e}") from e
        return int(resp.status), data

    # --- discovery ---

    def _resources(self, deadline: Deadline, api_version: str, reset: bool = False) -> dict[str, _Mapping]:
        """Returns the resources of an API group version by kind, from the cache or from discovery. A
        group version that the API does not have (404) gives {}. reset=True reads discovery again.
        Raises StatusError (not 404), Unreachable, WaitTimeout or JSONError as request() does, and
        JSONError if a resource in the answer is not an object."""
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
            listing = self.request(deadline, "GET", path)
        except StatusError as e:
            if e.code != 404:
                raise
            listing = {}
        for r in field_list(listing, f"GET {path}", "resources"):
            name = str(r.get("name") or "")
            if "/" in name:
                continue
            found.setdefault(str(r.get("kind")), _Mapping(path, name, bool(r.get("namespaced"))))
        with self._lock:
            self._mappings[key] = found
        return found

    def _mapping(self, deadline: Deadline, api_version: str, kind: str, retry: bool = True) -> _Mapping:
        """Returns the resource of a kind. Each request for an object comes here first: thus this is the
        one check of Limits.kinds. With retry, a kind that is not in the cache reads discovery again.
        Raises Refused before it sends anything if Limits.kinds does not have the kind. Raises
        InvalidValue if api_version has more than one "/". Raises KubeError if the API does not have the
        kind. Raises the errors of _resources()."""
        refuse_kind(self.limits, kind)
        if api_version.count("/") > 1:
            raise InvalidValue(f"unexpected GroupVersion string: {api_version}")
        found = self._resources(deadline, api_version).get(kind)
        if found is None and retry:
            # The kind can be newer than the cached discovery, for example a CRD that a test applied.
            found = self._resources(deadline, api_version, reset=True).get(kind)
        if found is None:
            raise KubeError(f'no matches for kind "{kind}" in version "{api_version}"')
        return found

    def _url(self, m: _Mapping, namespace: str | None, name: str = "", sub: str = "") -> str:
        """Returns the API path of the resource, the namespace ("" is "default", None is all namespaces),
        the name and the subresource. Raises nothing."""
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

    def ref_of(self, deadline: Deadline, obj: JSON) -> Ref:
        """Returns the Ref of an object. A namespaced kind with no namespace gets "default". Raises
        Refused, InvalidValue, KubeError and the errors of request() as _mapping() does."""
        api_version, kind, meta = (
            str(obj.get("apiVersion") or ""),
            str(obj.get("kind") or ""),
            obj.get("metadata") or {},
        )
        m = self._mapping(deadline, api_version, kind)
        namespace = ""
        if m.namespaced:
            namespace = str(meta.get("namespace") or "") or "default"
        return Ref(api_version, kind, str(meta.get("name") or ""), namespace)

    def apply(self, deadline: Deadline, obj: JSON) -> Ref:
        """Server-side apply one object, as it is. Returns its Ref. Raises Refused, InvalidValue or KubeError
        (an unknown kind) as _mapping() does. Raises StatusError if the API refuses the apply, KubeNotFound
        (404) for example if its namespace does not exist. Raises Unreachable, WaitTimeout and
        JSONError as request() does."""
        ref = self.ref_of(deadline, obj)
        meta = obj.setdefault("metadata", {})
        if ref.namespace:
            meta["namespace"] = ref.namespace
        else:
            meta.pop("namespace", None)
        m = self._mapping(deadline, ref.api_version, ref.kind)
        try:
            self.request(
                deadline,
                "PATCH",
                self._url(m, ref.namespace, ref.name),
                {"fieldManager": "ktest", "force": "true"},
                obj,
                "application/apply-patch+yaml",
            )
        except (KubeError, Unreachable) as e:
            raise _within(e, f"apply {ref}") from e
        return ref

    def get(self, deadline: Deadline, ref: Ref) -> JSON | None:
        """Returns the object, or None if the API answers 404 (no object, or no namespace). Raises
        Refused, InvalidValue or KubeError (an unknown kind) as _mapping() does. Raises StatusError for each other
        error answer, and Unreachable, WaitTimeout and JSONError as request() does, and JSONError if the
        object has no metadata.name."""
        m = self._mapping(deadline, ref.api_version, ref.kind)
        try:
            obj: JSON = self.request(deadline, "GET", self._url(m, ref.namespace, ref.name))
            return api_object(obj, ref.kind)[0]
        except (KubeError, Unreachable) as e:
            if is_not_found(e):
                return None
            raise _within(e, f"get {ref}") from e

    def list(self, deadline: Deadline, o: ListOptions) -> Items[JSON]:
        """Returns the objects of a kind, each with apiVersion and kind. [] if there is none. A
        namespace that does not exist has no objects: []. The API limit is o.limit (0: no limit).
        Items.truncated is True if the answer has a metadata.continue, or a
        metadata.remainingItemCount above 0: the API has more objects. Raises Refused as _mapping() does.
        Raises InvalidValue or KubeError (an unknown kind, no discovery retry) as _mapping() does. Raises
        StatusError if the API refuses the list, Unreachable, WaitTimeout and JSONError as request()
        does, and JSONError if the answer has no items list, an item is not an object, or
        remainingItemCount is not a number."""
        m = self._mapping(deadline, o.api_version, o.kind, retry=False)
        namespace = None if o.all_namespaces else (o.namespace or "default")
        query = {}
        if o.label_selector:
            query["labelSelector"] = o.label_selector
        if o.field_selector:
            query["fieldSelector"] = o.field_selector
        if o.limit:
            query["limit"] = str(o.limit)
        try:
            listing = self.request(deadline, "GET", self._url(m, namespace), query)
        except (KubeError, Unreachable) as e:
            raise _within(e, f"list {o.kind}") from e
        if "items" not in listing:
            raise JSONError(f"list {o.kind}: the answer has no items: {str(listing)[:200]}")
        items: list[JSON] = []
        kind = o.kind
        for item in field_list(listing, f"list {o.kind}", "items"):
            # As in the dynamic client, set apiVersion and kind of each item from the list.
            item.setdefault("apiVersion", listing.get("apiVersion", o.api_version))
            item.setdefault("kind", kind)
            items.append(item)
        return Items(items, truncated=has_more(listing))

    def patch(self, deadline: Deadline, ref: Ref, patch_type: str, patch: Any) -> None:
        """Patch an object with a merge, strategic or json patch. Raises InvalidValue for another patch
        type. Raises Refused, InvalidValue or KubeError (an unknown kind) as _mapping() does. Raises KubeNotFound if
        the object does not exist, StatusError if the API refuses the patch, and Unreachable,
        WaitTimeout and JSONError as request() does."""
        content = {
            "merge": "application/merge-patch+json",
            "strategic": "application/strategic-merge-patch+json",
            "json": "application/json-patch+json",
        }.get(patch_type)
        if content is None:
            raise InvalidValue(f'patch type must be merge, strategic or json, not "{patch_type}"')
        m = self._mapping(deadline, ref.api_version, ref.kind)
        try:
            self.request(
                deadline,
                "PATCH",
                self._url(m, ref.namespace, ref.name),
                {"fieldManager": "ktest"},
                patch,
                content,
            )
        except (KubeError, Unreachable) as e:
            raise _within(e, f"patch {ref}") from e

    def delete(self, deadline: Deadline, ref: Ref, wait: float, progress: Callable[[str], None] | None = None) -> None:
        """Delete an object, with foreground propagation. When wait > 0, wait until the object is gone.
        An API error during the wait does not stop the wait. `progress` gets a "still waiting" line each
        PROGRESS_EVERY seconds. Returns nothing.

        Raises Refused, InvalidValue or KubeError (an unknown kind) as _mapping() does. Raises KubeNotFound if the
        object does not exist, StatusError if the API refuses the delete, and Unreachable, WaitTimeout
        and JSONError as request() does. Raises WaitTimeout if the object is still present after `wait`
        seconds."""
        m = self._mapping(deadline, ref.api_version, ref.kind)
        body = {"kind": "DeleteOptions", "apiVersion": "v1", "propagationPolicy": "Foreground"}
        try:
            self.request(deadline, "DELETE", self._url(m, ref.namespace, ref.name), body=body)
        except (KubeError, Unreachable) as e:
            raise _within(e, f"delete {ref}") from e
        if wait <= 0:
            return
        start = reported = time.monotonic()
        wait_deadline = deadline.capped(wait)
        while True:
            try:
                if self.get(wait_deadline, ref) is None:
                    return
            except (KubeError, Unreachable, WaitTimeout, JSONError):
                pass  # the API can be busy: ask again
            if wait_deadline.expired():
                raise WaitTimeout(f"delete {ref}: gone", WaitResult(False, time.monotonic() - start, "present"))
            if progress and time.monotonic() - reported >= PROGRESS_EVERY:
                reported = time.monotonic()
                progress(progress_line(f"delete {ref}", reported - start, wait))
            wait_deadline.sleep(1)

    # --- typed reads ---

    def pod_log(self, deadline: Deadline, namespace: str, pod: str, query: dict[str, str]) -> tuple[bytes, bool]:
        """Returns the log of a pod as the API sends it, and True if the byte limit cut it. The query has
        the options of the API (container, tailLines, limitBytes, previous). The byte limit is the
        limitBytes value of the query. The client asks for one byte more
        (limitBytes = limit + 1): if that byte comes, the log is longer, and the client removes it.
        Raises Refused, InvalidValue or KubeError as _mapping() does. Raises StatusError, KubeNotFound,
        Unreachable and WaitTimeout as request_bytes() does."""
        m = self._mapping(deadline, "v1", "Pod")
        given = query.get("limitBytes")
        limit = int(given) if given else None
        sent = dict(query)
        if limit is not None:
            sent["limitBytes"] = str(limit + 1)
        data = self.request_bytes(deadline, "GET", self._url(m, namespace, pod, "log"), sent)
        if limit is None or len(data) <= limit:
            return data, False
        return data[:limit], True

    def node_proxy(self, deadline: Deadline, node: str, path: str) -> JSON:
        """Returns the answer of the kubelet of a node for a path of NODE_PROXY_PATHS, through the API
        server: GET /api/v1/nodes/<node>/<path>. Raises InvalidValue if the path is not in
        NODE_PROXY_PATHS. Raises Refused, InvalidValue or KubeError as _mapping() does (the kind Node).
        Raises KubeNotFound if the API answers 404, StatusError for another error answer (for example 503
        if the kubelet does not answer), Unreachable, WaitTimeout and JSONError as request() does, and
        JSONError if the answer is empty."""
        if path not in NODE_PROXY_PATHS:
            raise InvalidValue(f"{path!r} is not a proxy path of ktest-api: give one of {', '.join(NODE_PROXY_PATHS)}")
        m = self._mapping(deadline, "v1", "Node")
        return self.request(deadline, "GET", self._url(m, None, node, path))

    def health(self, deadline: Deadline, endpoint: str) -> tuple[bool, str]:
        """Returns the answer of a health endpoint of the API server: GET /<endpoint>?verbose. The bool is
        True for a 2xx code (healthy) and False for 500 (a check fails). The text has one line for each
        check. Raises InvalidValue if endpoint is not "readyz" or "livez". Raises StatusError for another
        code, and Refused, Unreachable and WaitTimeout as request_bytes() does."""
        if endpoint not in HEALTH_ENDPOINTS:
            raise InvalidValue(f"{endpoint!r} is not a health endpoint: give one of {', '.join(HEALTH_ENDPOINTS)}")
        code, data = self._send(deadline, "GET", f"/{endpoint}", {"verbose": "true"})
        healthy = 200 <= code < 300
        if not healthy and code != 500:
            raise _status_error(code, data)
        return healthy, data.decode(errors="replace")

    def server_version(self, deadline: Deadline) -> str:
        """Returns the gitVersion of the API server. Raises StatusError, Unreachable, WaitTimeout and JSONError
        as request() does, and JSONError if the answer has no gitVersion (a str that is not empty)."""
        version = self.request(deadline, "GET", "/version").get("gitVersion")
        if not isinstance(version, str) or not version:
            raise JSONError(f"GET /version: the answer has no gitVersion: {str(version)[:100]!r}")
        return version


def has_more(listing: JSON) -> bool:
    """Tells if a list answer of the API is a part of the list: its metadata has a continue token, or a
    remainingItemCount above 0.

    Returns:
        True if the API has more objects. Raises JSONError if metadata is not an object or
        remainingItemCount is not a number."""
    meta = field_dict(listing, "list", "metadata")
    remaining = meta.get("remainingItemCount") or 0
    if isinstance(remaining, bool) or not isinstance(remaining, int):
        raise JSONError(f"list: remainingItemCount is not a number: {str(remaining)[:200]}")
    return bool(meta.get("continue")) or remaining > 0


def pod_states(items: Iterable[JSON]) -> list[PodState]:
    """Returns the short state of each pod object, as in the STATUS column of kubectl. Raises JSONError
    if a pod or a field of a pod has a wrong type."""
    out = []
    for p in items:
        state, settled = pod_state(p)
        meta = field_dict(p, "Pod", "metadata")
        out.append(PodState(str(meta.get("namespace") or ""), str(meta.get("name") or ""), state, settled))
    return out


def pod_state(p: JSON) -> tuple[str, bool]:
    """Returns a short state as in the STATUS column of kubectl, and True if the pod is settled. A
    settled pod is running and ready, or finished, and has no deletionTimestamp. Raises JSONError if the
    pod is not an object, or a field that the state needs has a wrong type."""
    p, what = api_object(p, "Pod")
    meta, status = field_dict(p, what, "metadata"), field_dict(p, what, "status")
    if meta.get("deletionTimestamp"):
        return "Terminating", False
    statuses = [*field_list(status, what, "initContainerStatuses"), *field_list(status, what, "containerStatuses")]
    for s in statuses:
        reason = field_dict(s, what, "state", "waiting").get("reason")
        if reason:
            return str(reason), False
    phase = str(status.get("phase") or "")
    if phase in ("Succeeded", "Failed"):
        return phase, True
    if phase == "Running":
        for cond in field_list(status, what, "conditions"):
            if cond.get("type") == "Ready" and cond.get("status") == "True":
                return "Running", True
        return "NotReady", False
    return phase, False


def count_states(states: list[PodState]) -> dict[str, int]:
    """Returns the count of the pods in each state. Raises nothing."""
    counts: dict[str, int] = {}
    for s in states:
        counts[s.state] = counts.get(s.state, 0) + 1
    return counts


def format_counts(counts: dict[str, int]) -> str:
    """Returns the counts as text, sorted: "ContainerCreating=3 Running=80". Raises nothing."""
    return " ".join(f"{k}={counts[k]}" for k in sorted(counts))


def _status_error(code: int, data: bytes) -> StatusError:
    """Returns the error for an error answer of the API: KubeNotFound for 404, StatusError for each other
    code. The message is the message of a Status object, or else the start of the body. Raises
    nothing."""
    try:
        status = json.loads(data)
    except ValueError:
        status = None
    kind = KubeNotFound if code == 404 else StatusError
    if isinstance(status, dict) and status.get("kind") == "Status":
        return kind(code, str(status.get("reason") or ""), str(status.get("message") or ""))
    return kind(code, "", f"HTTP {code}: {data.decode(errors='replace').strip()[:200]}")


# --- manifests --------------------------------------------------------------------------------


class _ManifestLoader(yaml.SafeLoader):
    """As safe_load_all, but timestamps stay strings. The API must get them as they are written."""


_ManifestLoader.add_constructor("tag:yaml.org,2002:timestamp", lambda loader, node: loader.construct_scalar(node))


def decode(manifest: str) -> list[JSON]:
    """Returns the objects of a YAML (or JSON) manifest with one or more documents. decode() skips empty
    documents: a manifest with no objects gives [].

    Raises InvalidValue if the manifest is not valid, or an object has no apiVersion, kind or metadata.name."""
    try:
        docs = list(yaml.load_all(manifest, Loader=_ManifestLoader))  # noqa: S506 - a SafeLoader subclass
    except yaml.YAMLError as e:
        raise InvalidValue(f"manifest: {e}") from e
    objs: list[JSON] = []
    for doc in docs:
        if doc is None:
            continue
        meta = doc.get("metadata") if isinstance(doc, dict) else None
        if not isinstance(doc, dict) or not isinstance(meta, dict):
            raise InvalidValue("every object needs apiVersion, kind and metadata.name")
        required = (doc.get("apiVersion"), doc.get("kind"), meta.get("name"))
        if not all(isinstance(v, str) and v for v in required):
            raise InvalidValue("every object needs apiVersion, kind and metadata.name")
        for field in (*required, meta.get("namespace")):
            if field is not None:
                if not isinstance(field, str):
                    raise InvalidValue("every object field (apiVersion, kind, name, namespace) must be a str")
                try:
                    field.encode()
                except UnicodeEncodeError as e:
                    raise InvalidValue("manifest metadata has a character that is not valid Unicode") from e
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
    the metadata that the API server sets. Raises nothing."""
    out = copy.deepcopy(obj)
    out.pop("status", None)
    meta = out.get("metadata")
    if isinstance(meta, dict):
        for key in SERVER_FIELDS:
            meta.pop(key, None)
    return out
