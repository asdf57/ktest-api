"""An HTTP API for a site, with a Swagger page at /docs. It needs the extra ktest-api[server].

The server has one session at a time. POST /session opens it, and DELETE /session closes it. The
server records nothing and undoes nothing. When the server stops, it closes the open session.

    ktest-api serve --inventory hosts.yaml --ssh-key ~/.ssh/id    # http://127.0.0.1:8765/docs
"""

import secrets
import sys
import threading
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Annotated, Any

import uvicorn
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel

from ._current import KtestError
from ._json import plain
from .engine.site import Site, SiteError
from .session import Session, connect

TOKEN_ENV = "KTEST_API_TOKEN"  # the bearer token. serve needs it for an address other than loopback.


class NodeInfo(BaseModel):
    name: str
    address: str


class RunRequest(BaseModel):
    cmd: str
    sudo: bool = False
    timeout: float = 60


class RunResult(BaseModel):
    rc: int
    stdout: str
    stderr: str
    duration: float


class ApplyRequest(BaseModel):
    manifest: str  # YAML or JSON, one or more objects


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


class _State:
    """The state of the server: the site, the token, and the open session (at most one)."""

    def __init__(self, site: Site, token: str) -> None:
        self.site, self.token = site, token
        self.lock = threading.Lock()
        self.sessions: list[Session] = []

    def close(self) -> None:
        self.sessions.pop().close()


_bearer = HTTPBearer(auto_error=False)


def _state(request: Request) -> _State:
    state = request.app.state.server
    assert isinstance(state, _State)
    return state


def _authorize(request: Request, credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)]) -> None:
    token = _state(request).token
    given = credentials.credentials if credentials else ""
    if token and not secrets.compare_digest(given.encode(), token.encode()):
        raise HTTPException(401, "a valid bearer token is necessary")


def _session(request: Request) -> Session:
    sessions = _state(request).sessions
    if not sessions:
        raise HTTPException(409, "no open session: POST /session first")
    return sessions[0]


Current = Annotated[Session, Depends(_session)]
router = APIRouter()


@asynccontextmanager
async def _lifespan(api: FastAPI) -> AsyncGenerator[None]:
    yield
    state = api.state.server
    assert isinstance(state, _State)
    with state.lock:
        if state.sessions:
            state.close()


async def _ktest_error(_: Request, e: Exception) -> JSONResponse:
    return JSONResponse({"detail": str(e)}, status_code=400)


async def _not_found(_: Request, e: Exception) -> JSONResponse:
    return JSONResponse({"detail": str(e.args[0]) if e.args else "not found"}, status_code=404)


@router.post("/session", tags=["session"], status_code=204)
def open_session(request: Request) -> Response:
    """Open the session. The server has one session at a time."""
    state = _state(request)
    with state.lock:
        if state.sessions:
            raise HTTPException(409, "a session is open: DELETE /session first")
        state.sessions.append(connect(site=state.site, out=sys.stderr))
        return Response(status_code=204)


@router.delete("/session", tags=["session"], status_code=204)
def close_session(request: Request, _: Current) -> Response:
    """Close the session. It changes nothing on the site."""
    state = _state(request)
    with state.lock:
        state.close()
        return Response(status_code=204)


@router.get("/nodes", tags=["nodes"])
def nodes(s: Current) -> list[NodeInfo]:
    return [NodeInfo(name=n.name, address=n.address) for n in s.nodes]


@router.post("/nodes/{name}/run", tags=["nodes"])
def run(name: str, body: RunRequest, s: Current) -> RunResult:
    """Run a command on the node over SSH, as the SSH user, or under sudo with sudo=true. A failed
    command is not an error: see rc."""
    r = s.node(name).run(body.cmd, sudo=body.sudo, timeout=body.timeout, check=False)
    return RunResult(rc=r.rc, stdout=r.stdout, stderr=r.stderr, duration=r.duration)


@router.get("/k8s/objects", tags=["k8s"])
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


@router.get("/k8s/object", tags=["k8s"])
def k8s_get(s: Current, api_version: str, kind: str, name: str, namespace: str | None = None) -> dict[str, Any]:
    found = s.k8s.get(api_version, kind, name, namespace)
    if found is None:
        raise HTTPException(404, f"no {kind} {name}")
    return dict(found)


@router.post("/k8s/apply", tags=["k8s"], status_code=204)
def k8s_apply(body: ApplyRequest, s: Current) -> Response:
    """Server-side apply, as it is."""
    s.k8s.apply(body.manifest)
    return Response(status_code=204)


@router.delete("/k8s/object", tags=["k8s"], status_code=204)
def k8s_delete(s: Current, api_version: str, kind: str, name: str, namespace: str | None = None) -> Response:
    s.k8s.delete(api_version, kind, name, namespace)
    return Response(status_code=204)


@router.post("/wait/node_ready", tags=["wait"])
def node_ready(body: NodeReadyRequest, s: Current) -> WaitResponse:
    """Wait until the node is Ready, and reports boot_id if it is given. ok is false at the timeout."""
    r = s.wait.node_ready(body.node, boot_id=body.boot_id, timeout=body.timeout, on_timeout="return")
    return WaitResponse(ok=r.ok, elapsed=r.elapsed, state=plain(r.state))


@router.post("/wait/pods_settled", tags=["wait"])
def pods_settled(body: PodsSettledRequest, s: Current) -> WaitResponse:
    """Wait until each pod on the node is Running and Ready, or finished. ok is false at the timeout."""
    r = s.wait.pods_settled(body.node, namespace=body.namespace, timeout=body.timeout, on_timeout="return")
    return WaitResponse(ok=r.ok, elapsed=r.elapsed, state=plain(r.state))


def app(site: Site, token: str = "") -> FastAPI:
    """Returns the API for the site. With a token, each request must send "Authorization: Bearer <token>"."""
    api = FastAPI(title="ktest-api",
                  description="The nodes and the cluster of a site. Open a session first: POST /session.",
                  lifespan=_lifespan,
                  dependencies=[Depends(_authorize)])
    api.state.server = _State(site, token)
    api.add_exception_handler(KtestError, _ktest_error)
    api.add_exception_handler(KeyError, _not_found)
    api.include_router(router)
    return api


def serve(site: Site, host: str, port: int, token: str) -> None:
    """Run the server until it stops. An address other than loopback needs a token.

    Raises SiteError if the address is not loopback and the token is empty."""
    if not token and host not in ("127.0.0.1", "::1", "localhost"):
        raise SiteError(f"serve on {host}: set {TOKEN_ENV} (a bearer token) first")
    uvicorn.run(app(site, token), host=host, port=port)
