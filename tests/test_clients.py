"""The clients of other systems: OSB and Concourse against a local HTTP server, Shields against the fake engine."""

import http.server
import json
import threading
import unittest
from pathlib import Path
from typing import override

from _fake import SDKTestCase

from ktest_api import Error, JSONError
from ktest_api._inventory import Node as SiteNode
from ktest_api.concourse import Concourse
from ktest_api.osb import Osb
from ktest_api.shields import API_VERSION, KIND, NAMESPACE, POD_SELECTOR, Shield, Shields

NODES = [SiteNode("w1", "10.0.0.1", in_cluster=True)]


class _OSB(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        body = json.dumps({"lom": "10.0.40.12", "path": self.path}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    @override
    def log_message(self, format: str, *args: object) -> None:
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
        self.osb = Osb(f"http://127.0.0.1:{server.server_address[1]}/")

    def test_entry_is_parsed(self) -> None:
        entry = self.osb.entry(self.node_named("w1"), raw=True)
        assert entry is not None and entry.raw is not None
        self.assertEqual(entry.lom, "10.0.40.12")
        self.assertEqual(entry.raw["path"], "/nodes/w1")
        plain = self.osb.entry(self.node_named("w1"))
        assert plain is not None
        self.assertIsNone(plain.raw)

    def test_an_unreachable_api_raises_a_ktest_error(self) -> None:
        with self.assertRaisesRegex(Error, "OSB entry of w1: GET http://127.0.0.1:1/nodes/w1"):
            Osb("http://127.0.0.1:1").entry(self.node_named("w1"))


TOKEN = "access-1"
BUILDS = (Path(__file__).parent / "fixtures" / "concourse" / "builds-7.12.json").read_text()
BUILD = "/api/v1/teams/main/pipelines/deploy/jobs/unit/builds/"
EVENTS = [
    {"event": "status", "data": {"status": "started"}},
    {"event": "log", "data": {"origin": {"source": "stdout"}, "payload": "first line\n"}},
    {"event": "log", "data": {"origin": {"source": "stderr"}, "payload": "to stderr\n"}},
]


class _Concourse(http.server.BaseHTTPRequestHandler):
    logins: list[str] = []
    paths: list[str] = []

    def do_POST(self) -> None:
        form = self.rfile.read(int(self.headers["Content-Length"])).decode()
        _Concourse.logins.append(form)
        if "password=good" not in form or not self.headers["Authorization"].startswith("Basic "):
            self.reply(401, b'{"error":"access_denied"}')
            return
        self.reply(200, json.dumps({"access_token": TOKEN, "id_token": "id-1", "token_type": "bearer"}).encode())

    def do_GET(self) -> None:
        _Concourse.paths.append(self.path)
        if self.headers["Authorization"] != "Bearer " + TOKEN:
            self.reply(401, b"not authorized")
        elif self.path.startswith(BUILD.rstrip("/") + "?limit="):  # the job has 4 builds
            self.reply(200, BUILDS.encode())
        elif self.path in (BUILD + "12", BUILD + "12.2"):
            self.reply(200, json.dumps({"id": 40 if self.path.endswith("12") else 42}).encode())
        elif self.path == "/api/v1/builds/42/events":
            lines = [f"id: {i}\nevent: event\ndata: {json.dumps(e)}\n\n" for i, e in enumerate(EVENTS)]
            self.reply(200, ("".join(lines) + "event: end\ndata\n\n").encode())
        else:
            self.reply(404, b"not found")

    def reply(self, code: int, body: bytes) -> None:
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    @override
    def log_message(self, format: str, *args: object) -> None:
        pass


class ConcourseTest(unittest.TestCase):
    @override
    def setUp(self) -> None:
        _Concourse.logins, _Concourse.paths = [], []
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Concourse)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.url = f"http://127.0.0.1:{server.server_address[1]}/"

    def test_the_log_of_a_rerun(self) -> None:
        ci = Concourse(self.url, username="ktest", password="good")
        self.assertEqual(ci.build_log("deploy", "unit", build=12, attempt=2), "first line\nto stderr\n")
        self.assertEqual(_Concourse.paths, [BUILD + "12.2", "/api/v1/builds/42/events"])

    def test_one_login_for_many_calls(self) -> None:
        ci = Concourse(self.url, username="ktest", password="good")
        ci.build_log("deploy", "unit", build=12, attempt=2)
        ci.build_log("deploy", "unit", build=12, attempt=2)
        self.assertEqual(len(_Concourse.logins), 1)
        self.assertIn("grant_type=password", _Concourse.logins[0])

    def test_a_build_that_does_not_exist_is_none(self) -> None:
        ci = Concourse(self.url, username="ktest", password="good")
        self.assertIsNone(ci.build_log("deploy", "unit", build=99))
        self.assertIsNone(ci.build_log("deploy", "unit", build=12))  # build 12 has no events

    def test_the_builds_of_a_job_newest_first(self) -> None:
        ci = Concourse(self.url, username="ktest", password="good")
        builds = ci.builds("deploy", "unit", limit=4)
        assert builds is not None
        self.assertFalse(builds.truncated)  # the job has 4 builds
        self.assertEqual(_Concourse.paths, [BUILD.rstrip("/") + "?limit=5"])
        cut = ci.builds("deploy", "unit", limit=3)
        assert cut is not None
        self.assertEqual((len(cut), cut.truncated), (3, True))
        self.assertEqual(
            [(b.name, b.status) for b in builds],
            [("13", "started"), ("12.1", "succeeded"), ("12", "failed"), ("11", "pending")],
        )
        rerun = builds[1]
        self.assertEqual((rerun.id, rerun.team, rerun.pipeline, rerun.job), (4007, "main", "deploy", "unit"))
        self.assertEqual((rerun.start_time, rerun.end_time), (1797796800, 1797797100))
        self.assertEqual((builds[0].end_time, builds[3].start_time), (None, None))
        self.assertIsNone(ci.builds("deploy", "nosuch"))

    def test_a_wrong_password_raises_a_ktest_error(self) -> None:
        with self.assertRaisesRegex(Error, "login as ktest: 401"):
            Concourse(self.url, username="ktest", password="bad").build_log("deploy", "unit", build=12)


def _shield(name: str, protect: bool, protected: bool | None) -> dict[str, object]:
    obj: dict[str, object] = {"metadata": {"name": name, "namespace": "a"}, "spec": {"protect": protect}}
    if protected is not None:
        obj["status"] = {"protected": protected}
    return obj


def _pod(name: str, phase: str) -> dict[str, object]:
    return {
        "metadata": {"name": name, "namespace": NAMESPACE},
        "spec": {"nodeName": "w1"},
        "status": {"phase": phase, "containerStatuses": [{"ready": phase == "Running"}]},
    }


class ShieldsTest(SDKTestCase):
    def lists(self, shields: list[dict[str, object]], pods: list[dict[str, object]]) -> None:
        self.answer("k8s_list", lambda kind, **_: shields if kind == KIND else pods)

    def test_all_protected_needs_each_shield_protected(self) -> None:
        self.lists([_shield("x", True, True), _shield("y", True, False), _shield("z", False, None)], [])
        result = Shields(self.t.k8s).expect_all_protected(namespace="a")
        self.assertFalse(result.ok)
        self.assertEqual(result.evidence, {"shields": 3, "unprotected": ["y", "z"]})
        _, params = self.calls[-1]
        self.assertEqual(
            (params["api_version"], params["namespace"], params["all_namespaces"]), (API_VERSION, "a", False)
        )

    def test_all_protected_needs_a_shield(self) -> None:
        self.lists([], [])
        self.assertFalse(Shields(self.t.k8s).expect_all_protected())
        _, params = self.calls[-1]
        self.assertTrue(params["all_namespaces"])

    def test_a_shield_of_a_wrong_form_raises_json_error(self) -> None:
        for raw, why in (
            (
                {"metadata": {"name": "x", "namespace": "a"}, "spec": {"protect": "yes"}},
                "Shield a/x: spec.protect is not a bool",
            ),
            (
                {"metadata": {"name": "x", "namespace": "a"}, "status": {"protected": 1}},
                "Shield a/x: status.protected is not a bool",
            ),
            ({"metadata": {"name": "x", "namespace": "a"}, "spec": ["protect"]}, "Shield a/x: spec is not an object"),
            ({"metadata": "x"}, "metadata is not an object"),
            (["x"], "the API object is not a JSON object"),
        ):
            with self.subTest(raw=raw), self.assertRaisesRegex(JSONError, why):
                Shield.from_raw(raw)  # ty: ignore[invalid-argument-type]
        self.assertIsNone(
            Shield.from_raw({"metadata": {"name": "x"}, "spec": None, "status": {"protected": None}}).protected
        )

    def test_all_protected_passes(self) -> None:
        self.lists([_shield("x", True, True)], [])
        self.assertTrue(Shields(self.t.k8s).expect_all_protected(namespace="a"))

    def test_the_controller_pods_and_their_state(self) -> None:
        self.lists([], [_pod("shield-1", "Running"), _pod("shield-2", "Pending")])
        shields = Shields(self.t.k8s)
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
        self.assertFalse(Shields(self.t.k8s).installed())
        self.answer("k8s_get", {"metadata": {"name": "shields.shields.ktest.io"}})
        self.assertTrue(Shields(self.t.k8s).installed())


if __name__ == "__main__":
    unittest.main()
