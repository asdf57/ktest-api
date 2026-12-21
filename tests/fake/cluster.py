"""Fake nodes and a fake API server for sessions in tests.

The nodes are state directories. fake/ssh (first on PATH) runs their commands on this machine. A
run makes one call at the start (list the nodes). The API server answers it with an empty list."""

import http.server
import json
import os
import pathlib
import shutil
import threading
import urllib.parse
from typing import TypedDict, override


class Keywords(TypedDict):
    """The Platform keywords of the fake cluster."""

    kubeconfig: str
    inventory: str


FAKE_SSH = pathlib.Path(__file__).with_name("ssh")

RESOURCES = {
    "kind": "APIResourceList",
    "groupVersion": "v1",
    "resources": [
        {"name": "nodes", "kind": "Node", "namespaced": False, "verbs": ["list"]},
        {"name": "pods", "kind": "Pod", "namespaced": True, "verbs": ["list"]},
        {"name": "events", "kind": "Event", "namespaced": True, "verbs": ["list"]},
        {"name": "namespaces", "kind": "Namespace", "namespaced": False, "verbs": ["get", "list"]},
    ],
}
APPS = {
    "kind": "APIResourceList",
    "groupVersion": "apps/v1",
    "resources": [{"name": "deployments", "kind": "Deployment", "namespaced": True, "verbs": ["get", "list"]}],
}
DISCOVERY = {"/api/v1": RESOURCES, "/apis/apps/v1": APPS}


class _API(http.server.BaseHTTPRequestHandler):
    """A cluster with no nodes and no events. Its pods are server.pods (default: none). A pod log is
    server.log. A list and a log apply limit, tailLines and limitBytes as the API does. It records the
    method and the path of each call in server.calls. It answers each call other than GET with an empty
    object."""

    def do_GET(self) -> None:
        assert isinstance(self.server, _Server)
        self.server.calls.append((self.command, self.path))
        url = urllib.parse.urlsplit(self.path)
        query = dict(urllib.parse.parse_qsl(url.query))
        if url.path.endswith("/log"):
            lines = self.server.log.splitlines(keepends=True)
            text = "".join(lines[-int(query["tailLines"]) :] if "tailLines" in query else lines).encode()
            body = text[: int(query["limitBytes"])] if "limitBytes" in query else text
        elif url.path.endswith("/pods"):
            items = [{"metadata": {"name": name, "namespace": "n"}} for name in self.server.pods]
            limit = int(query.get("limit", len(items)))
            listing = {"items": items[:limit], "metadata": {"continue": "next" if len(items) > limit else ""}}
            body = json.dumps(listing).encode()
        else:
            body = json.dumps(DISCOVERY.get(url.path, {"items": []})).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_other(self) -> None:
        assert isinstance(self.server, _Server)
        self.server.calls.append((self.command, self.path))
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"{}")

    do_POST = do_PUT = do_PATCH = do_DELETE = do_other

    @override
    def log_message(self, format: str, *args: object) -> None:
        pass


class _Server(http.server.ThreadingHTTPServer):
    calls: list[tuple[str, str]]
    pods: list[str]
    log: str


class Cluster:
    """Two fake nodes, a and b, in `root`."""

    def __init__(self, root: str) -> None:
        self.root = pathlib.Path(root)
        self.api = _Server(("127.0.0.1", 0), _API)
        self.api.calls = []
        self.api.pods = []
        self.api.log = ""
        threading.Thread(target=self.api.serve_forever, daemon=True).start()
        (self.root / "bin").mkdir()
        shutil.copy(FAKE_SSH, self.root / "bin" / "ssh")
        (self.root / "inventory.yaml").write_text(
            "all: {hosts: {a: {ansible_host: a, ansible_user: root}, b: {ansible_host: b, ansible_user: root}}}\n"
        )
        for node in ("a", "b"):
            (self.root / "nodes" / node).mkdir(parents=True)
            (self.root / "nodes" / node / "boot_id").write_text("boot-1\n")
        port = self.api.server_address[1]
        (self.root / "kubeconfig").write_text(
            json.dumps(
                {
                    "apiVersion": "v1",
                    "kind": "Config",
                    "current-context": "fake",
                    "clusters": [{"name": "fake", "cluster": {"server": f"http://127.0.0.1:{port}"}}],
                    "users": [{"name": "fake", "user": {"token": "x"}}],
                    "contexts": [{"name": "fake", "context": {"cluster": "fake", "user": "fake"}}],
                }
            )
        )

    def config(self) -> "Keywords":
        """The Platform keywords for the two nodes."""
        return {"kubeconfig": str(self.root / "kubeconfig"), "inventory": str(self.root / "inventory.yaml")}

    def api_calls(self) -> list[tuple[str, str]]:
        """The method and the path of each call to the API server, oldest first."""
        return list(self.api.calls)

    def close(self) -> None:
        self.api.shutdown()
        self.api.server_close()

    def node_file(self, node: str, name: str) -> pathlib.Path:
        return self.root / "nodes" / node / name

    def env(self) -> dict[str, str]:
        """The environment that makes ssh the fake ssh."""
        return {"PATH": f"{self.root / 'bin'}:{os.environ['PATH']}", "KTEST_FAKE_NODES": str(self.root / "nodes")}
