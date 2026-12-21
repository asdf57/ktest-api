"""k8s.log_lines() and node.cri.log_lines(): the lines of a container log with their times, the exact request
and command, since, tail and the byte cut."""

import datetime
from typing import Any, override

from _fake import SDKTestCase

from ktest_api import InvalidValue, LogLine, Result
from ktest_api._inventory import Node as SiteNode
from ktest_api.result import log_lines, log_since

UTC = datetime.UTC
LOG = "2026-12-20T10:00:00.5Z one\n2026-12-20T10:00:01.000001Z two\n2026-12-20T10:00:02Z three\n"


def at(second: int, micro: int = 0) -> datetime.datetime:
    return datetime.datetime(2026, 12, 20, 10, 0, second, micro, tzinfo=UTC)


class LogLinesTest(SDKTestCase):
    @override
    def setUp(self) -> None:
        super().setUp()
        self.answer("node_list", [SiteNode("w1", "10.0.0.1", in_cluster=True)])

    def sent(self) -> list[Any]:
        return [c["cmd"] for m, c in self.calls if m == "exec"]

    def test_k8s_log_lines(self) -> None:
        self.answer("k8s_logs", LOG)
        lines = self.t.k8s.log_lines("ns", "p", since=at(0, 700000), tail=3)
        assert lines is not None
        self.assertEqual(
            list(lines), [LogLine(at(0, 500000), "one"), LogLine(at(1, 1), "two"), LogLine(at(2), "three")]
        )  # since goes to the API to the second: the API sends the line at 10:00:00.5
        self.assertFalse(lines.truncated)
        params = self.calls[-1][1]
        self.assertEqual((params["timestamps"], params["since"], params["tail"]), ("true", "2026-12-20T10:00:00Z", 3))

    def test_k8s_log_lines_cut_by_max_bytes(self) -> None:
        self.answer("k8s_logs", LOG)
        lines = self.t.k8s.log_lines("ns", "p", max_bytes=40)  # the cut is in the second line
        assert lines is not None
        self.assertEqual((list(lines), lines.truncated), ([LogLine(at(0, 500000), "one")], True))
        self.assertEqual(self.calls[-1][1]["max_bytes"], "40")

    def test_k8s_log_lines_not_there_and_wrong_values(self) -> None:
        self.answer("k8s_logs", None)
        self.answer("k8s_get", None)
        self.assertIsNone(self.t.k8s.log_lines("ns", "nosuch"))
        with self.assertRaises(InvalidValue):
            self.t.k8s.log_lines("ns", "p", tail=0)
        with self.assertRaises(InvalidValue):
            self.t.k8s.log_lines("ns", "p", max_bytes=0)
        with self.assertRaises(InvalidValue):
            self.t.k8s.log_lines("ns", "p", container="A B")

    def test_cri_log_lines_merge_the_streams(self) -> None:
        stderr = "WARN no config\n2026-12-20T11:00:00.75+01:00 err\n"
        self.answer("exec", Result(0, LOG, stderr, 0.0))
        lines = self.node_named("w1").cri.log_lines("c1", since=at(0), tail=5, max_bytes=1000)
        assert lines is not None
        self.assertEqual([line.text for line in lines], ["one", "err", "two", "three"])  # no crictl warning
        self.assertEqual(lines[1].time, at(0, 750000))
        self.assertFalse(lines.truncated)
        argv = ["crictl", "logs", "--timestamps", "--since", "2026-12-20T10:00:00Z", "--tail", "5"]
        self.assertEqual(self.sent(), [argv + ["--limit-bytes", "1001", "c1"]])

    def test_cri_log_lines_cut_and_not_found(self) -> None:
        self.answer("exec", Result(0, LOG, "", 0.0))
        lines = self.node_named("w1").cri.log_lines("c1", max_bytes=60)
        assert lines is not None
        self.assertEqual(([line.text for line in lines], lines.truncated), (["one", "two"], True))
        missing = 'level=fatal msg="rpc error: code = NotFound desc = an error occurred when try to find container"'
        self.answer("exec", Result(1, "", missing, 0.0))
        self.assertIsNone(self.node_named("w1").cri.log_lines("c1"))

    def test_the_helpers(self) -> None:
        self.assertEqual(log_lines([""]), ([], False))
        self.assertEqual(log_lines(["2026-12-20T10:00:00Z a\r\n"])[0], [LogLine(at(0), "a")])
        local = datetime.datetime(2026, 12, 20, 10, 0, 0, 900000)  # no zone: the local time of this machine
        self.assertEqual(log_since(local), local.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"))
        self.assertEqual(log_since(at(5, 999999)), "2026-12-20T10:00:05Z")
