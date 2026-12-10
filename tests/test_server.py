"""The HTTP API (server.py) against the fake nodes (fake/cluster.py), in this process."""

import os
import tempfile
import unittest
from typing import override
from unittest import mock

from fake.cluster import Cluster
from fastapi.testclient import TestClient

from ktest_api.engine.site import load
from ktest_api.server import app


class ServerTest(unittest.TestCase):

    @override
    def setUp(self) -> None:
        self.cluster = Cluster(self.enterContext(tempfile.TemporaryDirectory()))
        self.addCleanup(self.cluster.close)
        self.enterContext(mock.patch.dict(os.environ, self.cluster.env()))
        self.enterContext(mock.patch.object(tempfile, "tempdir", self.enterContext(tempfile.TemporaryDirectory())))
        self.site = load(str(self.cluster.root / "site.yaml"))

    def client(self, token: str = "") -> TestClient:
        return self.enterContext(TestClient(app(self.site, token)))

    def test_a_session_runs_commands_and_undoes_them(self) -> None:
        c = self.client()
        self.assertEqual(c.get("/nodes").status_code, 409)
        self.assertEqual(c.post("/session").status_code, 200)
        self.assertEqual(c.post("/session").status_code, 409)
        self.assertEqual([n["name"] for n in c.get("/nodes").json()], ["a", "b"])
        r = c.post("/nodes/a/run",
                   json={
                       "cmd": "touch $KTEST_FAKE_NODE/marker; echo hi",
                       "undo": "rm -f $KTEST_FAKE_NODE/marker"
                   }).json()
        self.assertEqual((r["rc"], r["stdout"]), (0, "hi\n"))
        self.assertTrue(self.cluster.node_file("a", "marker").exists())
        self.assertEqual(c.post("/nodes/a/run", json={"cmd": "exit 3"}).json()["rc"], 3)
        self.assertEqual(c.post("/nodes/ghost/run", json={"cmd": "true"}).status_code, 404)
        self.assertEqual(c.get("/k8s/objects", params={"api_version": "v1", "kind": "Pod"}).json(), [])
        self.assertEqual(c.delete("/session").json()["left"], 0)
        self.assertFalse(self.cluster.node_file("a", "marker").exists())

    def test_the_server_closes_the_open_session_when_it_stops(self) -> None:
        with TestClient(app(self.site)) as c:
            c.post("/session")
            c.post("/nodes/b/run", json={"cmd": "touch $KTEST_FAKE_NODE/m", "undo": "rm -f $KTEST_FAKE_NODE/m"})
            self.assertTrue(self.cluster.node_file("b", "m").exists())
        self.assertFalse(self.cluster.node_file("b", "m").exists())

    def test_a_token(self) -> None:
        c = self.client("s3cret")
        self.assertEqual(c.post("/session").status_code, 401)
        self.assertEqual(c.post("/session", headers={"Authorization": "Bearer nope"}).status_code, 401)
        auth = {"Authorization": "Bearer s3cret"}
        self.assertEqual(c.post("/session", headers=auth).status_code, 200)
        self.assertEqual(c.delete("/session", headers=auth).json()["left"], 0)


if __name__ == "__main__":
    unittest.main()
