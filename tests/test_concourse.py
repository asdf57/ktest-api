"""The Concourse client reads the log lines from the event stream of a build."""

import json
import unittest
from collections.abc import Iterator
from typing import override

import httpx

from ktest_api import Unreachable
from ktest_api.concourse import _log_lines


def event(payload: str) -> str:
    return "event: event\ndata: " + json.dumps({"event": "log", "data": {"payload": payload}}) + "\n\n"


def stream(body: httpx.SyncByteStream | str) -> httpx.Response:
    """The open answer of a fake Concourse that sends the body. The body is not read yet."""
    content = body if isinstance(body, httpx.SyncByteStream) else body.encode()
    client = httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, content=content)))
    return client.send(client.build_request("GET", "http://ci.test/api/v1/builds/1/events"), stream=True)


class _Broken(httpx.SyncByteStream):
    """A stream that sends one event, then breaks as a closed connection."""

    @override
    def __iter__(self) -> Iterator[bytes]:
        yield event("1\n").encode()
        raise httpx.RemoteProtocolError("peer closed connection without sending complete message body")


class ConcourseTest(unittest.TestCase):
    def test_a_payload_can_have_many_lines_or_a_part_of_one(self) -> None:
        body = event("a\nb") + event("c part1") + event(" part2\nd\n") + event("e") + "event: end\ndata: \n\n"
        self.assertEqual(list(_log_lines(stream(body), 5)), ["a", "bc part1 part2", "d", "e"])

    def test_max_bytes_stops_after_the_line_that_reaches_it(self) -> None:
        events = stream(event("aa\nbb\ncc\ndd\n") + "event: end\ndata: \n\n")
        self.assertEqual(list(_log_lines(events, 5, max_bytes=6)), ["aa", "bb"])
        self.assertTrue(events.is_closed)
        self.assertEqual(list(_log_lines(stream(event("aa\n")), 5, max_bytes=100)), ["aa"])

    def test_the_stream_closes_when_the_caller_stops(self) -> None:
        events = stream(event("1\n2\n3\n") + "event: end\ndata: \n\n")
        lines = _log_lines(events, 5)
        self.assertEqual(next(lines), "1")
        lines.close()
        self.assertTrue(events.is_closed)

    def test_the_lines_after_the_end_event_are_not_read(self) -> None:
        body = event("x\n") + "event: end\ndata: \n\n" + event("after\n")
        self.assertEqual(list(_log_lines(stream(body), 5)), ["x"])

    def test_a_broken_stream_is_unreachable(self) -> None:
        lines = _log_lines(stream(_Broken()), 5)
        self.assertEqual(next(lines), "1")
        with self.assertRaisesRegex(Unreachable, "concourse: the log stream: peer closed connection"):
            next(lines)


if __name__ == "__main__":
    unittest.main()
