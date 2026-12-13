"""Extensions (ktest_api.ext): OSB against a local HTTP server, Shields against the fake engine."""

import http.server
import json
import os
import threading
import unittest
from typing import override
from unittest import mock

from _fake import SDKTestCase

from ktest_api.engine.site import Node as SiteNode
from ktest_api import KtestError
from ktest_api.ext.osb import Osb
from ktest_api.ext.shields import API_VERSION, KIND, NAMESPACE, POD_SELECTOR, Shields

NODES = [SiteNode("w1", "10.0.0.1", in_cluster=True)]


class _OSB(http.server.BaseHTTPRequestHandler):

    def do_GET(self) -> None:
        body = json.dumps({"lom": "10.0.40.12", "path": self.path}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    @override
    def log_message(self, format: str, *args: object) -> None:  # pylint: disable=redefined-builtin
        pass


class OsbTest(SDKTestCase):

    @override
    def setUp(self) -> None:
        super().setUp()
        self.answer("node_list", NODES)
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _OSB)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_address[1]}"
        self.enterContext(mock.patch.dict(os.environ, {"KTEST_OSB_URL": url}))

    def test_entry_is_parsed(self) -> None:
        entry = Osb(self.t.node("w1")).entry()
        self.assertEqual(entry.lom, "10.0.40.12")
        self.assertEqual(entry.raw.str("path"), "/nodes/w1")

    def test_no_url_raises_a_ktest_error(self) -> None:
        with mock.patch.dict(os.environ, {"KTEST_OSB_URL": ""}):
            with self.assertRaisesRegex(KtestError, "w1: KTEST_OSB_URL is not set"):
                Osb(self.t.node("w1")).entry()

    def test_an_unreachable_api_raises_a_ktest_error(self) -> None:
        with mock.patch.dict(os.environ, {"KTEST_OSB_URL": "http://127.0.0.1:1"}):
            with self.assertRaisesRegex(KtestError, "OSB entry of w1: GET http://127.0.0.1:1/nodes/w1"):
                Osb(self.t.node("w1")).entry()


def _shield(name: str, protect: bool, protected: bool | None) -> dict[str, object]:
    obj: dict[str, object] = {"metadata": {"name": name, "namespace": "a"}, "spec": {"protect": protect}}
    if protected is not None:
        obj["status"] = {"protected": protected}
    return obj


def _pod(name: str, phase: str) -> dict[str, object]:
    return {
        "metadata": {
            "name": name,
            "namespace": NAMESPACE
        },
        "spec": {
            "nodeName": "w1"
        },
        "status": {
            "phase": phase,
            "containerStatuses": [{
                "ready": phase == "Running"
            }]
        },
    }


class ShieldsTest(SDKTestCase):

    def lists(self, shields: list[dict[str, object]], pods: list[dict[str, object]]) -> None:
        self.answer("k8s_list", lambda kind, **_: shields if kind == KIND else pods)

    def test_all_protected_needs_each_shield_protected(self) -> None:
        self.lists([_shield("x", True, True), _shield("y", True, False), _shield("z", False, None)], [])
        result = Shields(self.t).expect_all_protected(namespace="a")
        self.assertFalse(result.ok)
        self.assertEqual(result.evidence, {"shields": 3, "unprotected": ["y", "z"]})
        _, params = self.calls[-1]
        self.assertEqual((params["api_version"], params["namespace"], params["all_namespaces"]),
                         (API_VERSION, "a", False))

    def test_all_protected_needs_a_shield(self) -> None:
        self.lists([], [])
        self.assertFalse(Shields(self.t).expect_all_protected())
        _, params = self.calls[-1]
        self.assertTrue(params["all_namespaces"])

    def test_all_protected_passes(self) -> None:
        self.lists([_shield("x", True, True)], [])
        self.assertTrue(Shields(self.t).expect_all_protected(namespace="a"))

    def test_the_controller_pods_and_their_state(self) -> None:
        self.lists([], [_pod("shield-1", "Running"), _pod("shield-2", "Pending")])
        shields = Shields(self.t)
        self.assertEqual([p.name for p in shields.pods()], ["shield-1", "shield-2"])
        _, params = self.calls[-1]
        self.assertEqual((params["namespace"], params["label_selector"]), (NAMESPACE, POD_SELECTOR))
        running = shields.expect_controller_running()
        self.assertTrue(running.ok)
        self.assertEqual(running.evidence, {"pods": ["shield-1", "shield-2"], "running": ["shield-1"]})
        self.lists([], [_pod("shield-2", "Pending")])
        self.assertFalse(shields.expect_controller_running())

    def test_installed_asks_for_the_crd(self) -> None:
        self.answer("k8s_get", None)
        self.assertFalse(Shields(self.t).installed())
        self.answer("k8s_get", {"metadata": {"name": "shields.shields.ktest.io"}})
        self.assertTrue(Shields(self.t).installed())


if __name__ == "__main__":
    unittest.main()
