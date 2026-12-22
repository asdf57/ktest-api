"""The clients of other systems: OSB and Concourse against a local HTTP server."""

import http.server
import json
import threading
import unittest
from pathlib import Path
from typing import override

from _fake import SDKTestCase

from ktest_api import Error
from ktest_api._inventory import Node as SiteNode
from ktest_api.concourse import Concourse
from ktest_api.osb import Osb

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


if __name__ == "__main__":
    unittest.main()
