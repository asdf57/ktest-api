"""Fake nodes and a fake API server for sessions in tests.

The nodes are state directories. fake/ssh (first on PATH) runs their commands on this machine. A
run makes one call at the start (list the nodes). The API server answers it with an empty list."""

import http.server
import json
import os
import pathlib
import shutil
import threading
from typing import override

from ktest_api import Config

FAKE_SSH = pathlib.Path(__file__).with_name("ssh")

RESOURCES = {
    "kind":
    "APIResourceList",
    "groupVersion":
    "v1",
    "resources": [
        {
            "name": "nodes",
            "kind": "Node",
            "namespaced": False,
            "verbs": ["list"]
        },
        {
            "name": "pods",
            "kind": "Pod",
            "namespaced": True,
            "verbs": ["list"]
        },
        {
            "name": "events",
            "kind": "Event",
            "namespaced": True,
            "verbs": ["list"]
        },
    ]
}


class _API(http.server.BaseHTTPRequestHandler):
    """An empty cluster: no nodes, no pods, no events."""

    def do_GET(self) -> None:
        body = json.dumps(RESOURCES if self.path.split("?")[0] == "/api/v1" else {"items": []}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    @override
    def log_message(self, format: str, *args: object) -> None:
        pass


class Cluster:
    """Two fake nodes, a and b, in `root`."""

    def __init__(self, root: str) -> None:
        self.root = pathlib.Path(root)
        self.api = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _API)
        threading.Thread(target=self.api.serve_forever, daemon=True).start()
        (self.root / "bin").mkdir()
        shutil.copy(FAKE_SSH, self.root / "bin" / "ssh")
        (self.root / "inventory.yaml").write_text(
            "all: {hosts: {a: {ansible_host: a, ansible_user: root}, b: {ansible_host: b, ansible_user: root}}}\n")
        for node in ("a", "b"):
            (self.root / "nodes" / node).mkdir(parents=True)
            (self.root / "nodes" / node / "boot_id").write_text("boot-1\n")
        port = self.api.server_address[1]
        (self.root / "kubeconfig").write_text(
            json.dumps({
                "apiVersion": "v1",
                "kind": "Config",
                "current-context": "fake",
                "clusters": [{
                    "name": "fake",
                    "cluster": {
                        "server": f"http://127.0.0.1:{port}"
                    }
                }],
                "users": [{
                    "name": "fake",
                    "user": {
                        "token": "x"
                    }
                }],
                "contexts": [{
                    "name": "fake",
                    "context": {
                        "cluster": "fake",
                        "user": "fake"
                    }
                }],
            }))

    def config(self) -> Config:
        """The connect() keywords for the two nodes."""
        return {"kubeconfig": str(self.root / "kubeconfig"), "inventory": str(self.root / "inventory.yaml")}

    def close(self) -> None:
        self.api.shutdown()
        self.api.server_close()

    def node_file(self, node: str, name: str) -> pathlib.Path:
        return self.root / "nodes" / node / name

    def env(self) -> dict[str, str]:
        """The environment that makes ssh the fake ssh."""
        return {"PATH": f"{self.root / 'bin'}:{os.environ['PATH']}", "KTEST_FAKE_NODES": str(self.root / "nodes")}
