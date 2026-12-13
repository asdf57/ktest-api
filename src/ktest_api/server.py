"""An HTTP API for a site, with a Swagger page at /docs. It needs the extra ktest-api[server].

The server has one session at a time. POST /session opens it. DELETE /session undoes its changes
and closes it. When the server stops, it closes the open session.

    ktest-api serve --inventory hosts.yaml --ssh-key ~/.ssh/id    # http://127.0.0.1:8765/docs
"""

import secrets
import sys
import threading
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Annotated, Any

import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel

from ._current import KtestError
from ._json import plain
from .engine.site import Site, SiteError
from .session import Session, connect

TOKEN_ENV = "KTEST_API_TOKEN"  # the bearer token. serve needs it for an address other than loopback.


class OpenSession(BaseModel):
    state: str  # the state directory: `ktest-api recover <state>` runs the undo entries that the session leaves


class ClosedSession(BaseModel):
    left: int  # the number of undo entries that are left. 0 when the undo is complete.
    state: str


class NodeInfo(BaseModel):
    name: str
    address: str


class RunRequest(BaseModel):
    cmd: str
    sudo: bool = True
    timeout: float = 60
    undo: str | None = None  # a command that undoes cmd when the session closes


class RunResult(BaseModel):
    rc: int
    stdout: str
    stderr: str
    duration: float


class ApplyRequest(BaseModel):
    manifest: str  # YAML or JSON, one or more objects
    undo: bool = True  # delete the objects when the session closes


class NodeReadyRequest(BaseModel):
    node: str
    boot_id: str | None = None
    timeout: float = 600


class PodsSettledRequest(BaseModel):
    node: str
    namespace: str | None = None
    timeout: float = 600


class WaitResponse(BaseModel):
    ok: bool
    elapsed: float
    state: Any


def app(site: Site, token: str = "") -> FastAPI:
    """Returns the API for the site. With a token, each request must send "Authorization: Bearer <token>"."""
    lock = threading.Lock()
    open_sessions: list[Session] = []
    bearer = HTTPBearer(auto_error=False)

    def authorize(credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]) -> None:
        given = credentials.credentials if credentials else ""
        if token and not secrets.compare_digest(given.encode(), token.encode()):
            raise HTTPException(401, "a valid bearer token is necessary")

    def session() -> Session:
        if not open_sessions:
            raise HTTPException(409, "no open session: POST /session first")
        return open_sessions[0]

    def close() -> ClosedSession:
        s = open_sessions.pop()
        return ClosedSession(left=s.close(), state=s.state)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncGenerator[None]:
        yield
        with lock:
            if open_sessions:
                close()

    api = FastAPI(title="ktest-api",
                  description="The nodes and the cluster of a site. Open a session first: POST /session.",
                  lifespan=lifespan,
                  dependencies=[Depends(authorize)])
    Current = Annotated[Session, Depends(session)]

    @api.exception_handler(KtestError)
    async def ktest_error(_: Request, e: KtestError) -> JSONResponse:
        return JSONResponse({"detail": str(e)}, status_code=400)

    @api.exception_handler(KeyError)
    async def not_found(_: Request, e: KeyError) -> JSONResponse:
        return JSONResponse({"detail": str(e.args[0]) if e.args else "not found"}, status_code=404)

    @api.post("/session", tags=["session"])
    def open_session() -> OpenSession:
        """Open the session. The server has one session at a time."""
        with lock:
            if open_sessions:
                raise HTTPException(409, "a session is open: DELETE /session first")
            s = connect(site=site, yes=True, out=sys.stderr)
            open_sessions.append(s)
            return OpenSession(state=s.state)

    @api.delete("/session", tags=["session"])
    def close_session(_: Current) -> ClosedSession:
        """Undo the changes of the session (newest first) and close it."""
        with lock:
            return close()

    @api.get("/nodes", tags=["nodes"])
    def nodes(s: Current) -> list[NodeInfo]:
        return [NodeInfo(name=n.name, address=n.address) for n in s.nodes]

    @api.post("/nodes/{name}/run", tags=["nodes"])
    def run(name: str, body: RunRequest, s: Current) -> RunResult:
        """Run a command on the node over SSH. A failed command is not an error: see rc."""
        r = s.node(name).run(body.cmd, sudo=body.sudo, timeout=body.timeout, check=False, undo=body.undo)
        return RunResult(rc=r.rc, stdout=r.stdout, stderr=r.stderr, duration=r.duration)

    @api.get("/k8s/objects", tags=["k8s"])
    def k8s_list(s: Current,
                 api_version: str,
                 kind: str,
                 namespace: str | None = None,
                 label_selector: str | None = None,
                 field_selector: str | None = None) -> list[dict[str, Any]]:
        """The objects of a kind. Without a namespace, the objects of all namespaces."""
        found = s.k8s.list(api_version,
                           kind,
                           namespace=namespace,
                           all_namespaces=namespace is None,
                           label_selector=label_selector,
                           field_selector=field_selector)
        return [dict(o) for o in found]

    @api.get("/k8s/object", tags=["k8s"])
    def k8s_get(s: Current, api_version: str, kind: str, name: str, namespace: str | None = None) -> dict[str, Any]:
        found = s.k8s.get(api_version, kind, name, namespace)
        if found is None:
            raise HTTPException(404, f"no {kind} {name}")
        return dict(found)

    @api.post("/k8s/apply", tags=["k8s"], status_code=204)
    def k8s_apply(body: ApplyRequest, s: Current) -> Response:
        """Server-side apply. With undo, the session deletes the objects when it closes."""
        s.k8s.apply(body.manifest, undo=body.undo)
        return Response(status_code=204)

    @api.delete("/k8s/object", tags=["k8s"], status_code=204)
    def k8s_delete(s: Current, api_version: str, kind: str, name: str, namespace: str | None = None) -> Response:
        s.k8s.delete(api_version, kind, name, namespace)
        return Response(status_code=204)

    @api.post("/wait/node_ready", tags=["wait"])
    def node_ready(body: NodeReadyRequest, s: Current) -> WaitResponse:
        """Wait until the node is Ready, and reports boot_id if it is given. ok is false at the timeout."""
        r = s.wait.node_ready(body.node, boot_id=body.boot_id, timeout=body.timeout, on_timeout="return")
        return WaitResponse(ok=r.ok, elapsed=r.elapsed, state=plain(r.state))

    @api.post("/wait/pods_settled", tags=["wait"])
    def pods_settled(body: PodsSettledRequest, s: Current) -> WaitResponse:
        """Wait until each pod on the node is Running and Ready, or finished. ok is false at the timeout."""
        r = s.wait.pods_settled(body.node, namespace=body.namespace, timeout=body.timeout, on_timeout="return")
        return WaitResponse(ok=r.ok, elapsed=r.elapsed, state=plain(r.state))

    return api


def serve(site: Site, host: str, port: int, token: str) -> None:
    """Run the server until it stops. An address other than loopback needs a token.

    Raises SiteError if the address is not loopback and the token is empty."""
    if not token and host not in ("127.0.0.1", "::1", "localhost"):
        raise SiteError(f"serve on {host}: set {TOKEN_ENV} (a bearer token) first")
    uvicorn.run(app(site, token), host=host, port=port)
