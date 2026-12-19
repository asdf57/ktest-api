"""The Kubernetes client of ktest-api: apply, get, list, patch and delete for each kind, and the
node and pod reads that the waits need. It uses plain REST over http.client, with the certificates,
tokens and exec plugins of the kubeconfig, API discovery from kind to resource, and server-side
apply."""

import copy
import base64
import datetime
import builtins
import http.client
import json
import os
import pathlib
import ssl
import subprocess
import tempfile
import threading
import time
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, override

import yaml

from .._progress import PROGRESS_EVERY, progress_line
from .._current import KtestError
from .proc import Context
from .inventory import Discovered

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


# --- kubeconfig ---------------------------------------------------------------------------------


@dataclass
class _Auth:
    server: str
    ca_file: str = ""
    insecure: bool = False
    cert_file: str = ""
    key_file: str = ""
    ca: bytes = b""  # the *-data values: they have priority over the files
    cert: bytes = b""
    key: bytes = b""
    token: str = ""
    token_file: str = ""
    exec_spec: JSON | None = None


def _named(cfg: dict[str, Any], section: str, name: str) -> JSON:
    """The item of a kubeconfig section ("contexts", "clusters", "users") with the name, or {}."""
    for item in cfg.get(section) or []:
        if item.get("name") == name:
            return dict(item.get(section[:-1]) or {})
    return {}


def _rel(base: str, p: Any) -> str:
    """A path of the kubeconfig, relative to its directory `base`."""
    p = str(p or "")
    if p and not os.path.isabs(p):
        p = os.path.join(base, p)
    return p


def _data(section: JSON, key: str) -> bytes:
    """The base64 data of a key, decoded."""
    return base64.b64decode(str(section.get(key) or ""))


def _load_kubeconfig(path: str, context_name: str = "") -> _Auth:
    """The server and the credentials of a context. Default: the current-context."""
    try:
        with open(path, encoding="utf-8") as f:
            cfg = yaml.safe_load(f) or {}
    except FileNotFoundError:
        raise KubeError(f"kubeconfig {path}: no such file") from None
    except yaml.YAMLError as e:
        raise KubeError(f"kubeconfig {path}: {e}") from None
    base = os.path.dirname(os.path.abspath(path))
    current = context_name or cfg.get("current-context") or ""
    if not current:
        raise KubeError(f"kubeconfig {path}: no current-context")
    context = _named(cfg, "contexts", current)
    if not context:
        raise KubeError(f'kubeconfig {path}: no context "{current}"')
    cluster = _named(cfg, "clusters", str(context.get("cluster") or ""))
    user = _named(cfg, "users", str(context.get("user") or ""))
    server = str(cluster.get("server") or "")
    if not server:
        raise KubeError(f'kubeconfig {path}: no server for cluster "{context.get("cluster")}"')

    auth = _Auth(server=server, insecure=bool(cluster.get("insecure-skip-tls-verify")))
    auth.ca_file, auth.ca = (
        _rel(base, cluster.get("certificate-authority")),
        _data(cluster, "certificate-authority-data"),
    )
    auth.cert_file, auth.cert = _rel(base, user.get("client-certificate")), _data(user, "client-certificate-data")
    auth.key_file, auth.key = _rel(base, user.get("client-key")), _data(user, "client-key-data")
    auth.token = str(user.get("token") or "")
    auth.token_file = _rel(base, user.get("tokenFile"))
    if isinstance(user.get("exec"), dict):
        auth.exec_spec = dict(user["exec"])
    return auth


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
        self._auth = _load_kubeconfig(kubeconfig, context)
        self.host = self._auth.server
        url = urllib.parse.urlsplit(self._auth.server)
        self._https = url.scheme == "https"
        self._netloc = url.netloc
        self._prefix = url.path.rstrip("/")
        self._local = threading.local()
        self._lock = threading.Lock()
        self._mappings: dict[tuple[str, str], dict[str, _Mapping]] = {}
        self._exec_token: tuple[str, float] | None = None
        self._ssl: ssl.SSLContext | None = None

    # --- transport ---

    def _context(self) -> ssl.SSLContext:
        with self._lock:
            if self._ssl is not None:
                return self._ssl
            a = self._auth
            if a.ca:
                ctx = ssl.create_default_context(cadata=a.ca.decode())
            else:
                ctx = ssl.create_default_context(cafile=a.ca_file or None)
            if a.insecure:
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
            if a.cert or a.key:
                # ssl reads a client key only from a file. The file exists only while ssl loads it.
                with tempfile.TemporaryDirectory(prefix="ktest-kube-") as tmp:
                    cert, key = os.path.join(tmp, "cert"), os.path.join(tmp, "key")
                    for path, content, name in ((cert, a.cert, a.cert_file), (key, a.key, a.key_file)):
                        with open(os.open(path, os.O_WRONLY | os.O_CREAT, 0o600), "wb") as f:
                            f.write(content or pathlib.Path(name).read_bytes())
                    ctx.load_cert_chain(cert, key)
            elif a.cert_file and a.key_file:
                ctx.load_cert_chain(a.cert_file, a.key_file)
            self._ssl = ctx
            return ctx

    def _conn(self, timeout: float) -> http.client.HTTPConnection:
        conn = getattr(self._local, "conn", None)
        if not isinstance(conn, http.client.HTTPConnection):
            if self._https:
                conn = http.client.HTTPSConnection(self._netloc, context=self._context(), timeout=timeout)
            else:
                conn = http.client.HTTPConnection(self._netloc, timeout=timeout)
            self._local.conn = conn
        conn.timeout = timeout
        if conn.sock is not None:
            conn.sock.settimeout(timeout)
        return conn

    def _bearer(self) -> str:
        if self._auth.token:
            return self._auth.token
        if self._auth.token_file:
            with open(self._auth.token_file, encoding="utf-8") as f:
                return f.read().strip()
        if self._auth.exec_spec is not None:
            return self._exec_credential()
        return ""

    def _exec_credential(self) -> str:
        with self._lock:
            if self._exec_token is not None and self._exec_token[1] > time.time() + 10:
                return self._exec_token[0]
            spec = self._auth.exec_spec or {}
            env = dict(os.environ)
            for item in spec.get("env") or []:
                env[str(item.get("name"))] = str(item.get("value"))
            env["KUBERNETES_EXEC_INFO"] = json.dumps(
                {
                    "apiVersion": spec.get("apiVersion", "client.authentication.k8s.io/v1beta1"),
                    "kind": "ExecCredential",
                    "spec": {"interactive": False},
                }
            )
            proc = subprocess.run(
                [str(spec.get("command")), *[str(a) for a in spec.get("args") or []]],
                env=env,
                capture_output=True,
                check=False,
            )
            if proc.returncode != 0:
                raise KubeError(
                    f"getting credentials: exec: executable {spec.get('command')} failed"
                    f" with exit code {proc.returncode}"
                )
            status = (json.loads(proc.stdout) or {}).get("status") or {}
            token = str(status.get("token") or "")
            expiry = time.time() + 300
            stamp = status.get("expirationTimestamp")
            if isinstance(stamp, str):
                try:
                    expiry = datetime.datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
                except ValueError:
                    pass
            self._exec_token = (token, expiry)
            return token

    def request(
        self,
        ctx: Context,
        method: str,
        path: str,
        query: dict[str, str] | None = None,
        body: bytes | None = None,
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
        body: bytes | None = None,
        content_type: str = "application/json",
    ) -> bytes:
        """Do one API call, and return the body of the response as it is (for example a pod log).

        Raises StatusError if the API returns an error. Raises KubeError if the API does not answer."""
        ctx.raise_if_done()
        url = self._prefix + path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        headers = {"User-Agent": "ktest", "Accept": "application/json, */*"}
        if body is not None:
            headers["Content-Type"] = content_type
        token = self._bearer()
        if token:
            headers["Authorization"] = "Bearer " + token
        timeout = ctx.remaining()
        status, data = self._send(method, url, body, headers, timeout if timeout is not None else 60.0, ctx)
        if status >= 400:
            raise _status_error(status, data)
        return data

    def _send(
        self, method: str, url: str, body: bytes | None, headers: dict[str, str], timeout: float, ctx: Context
    ) -> tuple[int, bytes]:
        """Do one HTTP exchange on the connection of this thread. If a keep-alive connection is
        closed, try again one time."""
        attempt = 0
        while True:
            conn = self._conn(timeout)
            try:
                conn.request(method, url, body=body, headers=headers)
                resp = conn.getresponse()
                return resp.status, resp.read()
            except (http.client.HTTPException, ConnectionError, OSError) as e:
                conn.close()
                self._local.conn = None
                attempt += 1
                if attempt >= 2 or isinstance(e, TimeoutError):
                    done = ctx.err()
                    raise KubeError(f'{method.title()} "{self.host}{url}": {done if done is not None else e}') from None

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
                json.dumps(obj).encode(),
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
                json.dumps(patch).encode(),
                content,
            )
        except KubeError as e:
            raise KubeError(f"patch {ref}: {e}") from None

    def delete(self, ctx: Context, ref: Ref, wait: float, progress: Callable[[str], None] | None = None) -> None:
        """Delete an object. An object that does not exist is not an error. When wait > 0, wait until
        the object is gone. `progress` gets a "still waiting" line each PROGRESS_EVERY seconds.

        Raises KubeError if the object is still present after `wait` seconds."""
        m = self._mapping(ctx, ref.api_version, ref.kind)
        body = json.dumps({"kind": "DeleteOptions", "apiVersion": "v1", "propagationPolicy": "Foreground"}).encode()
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
