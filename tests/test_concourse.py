"""The Concourse client reads the log lines from the event stream of a build."""

import json
import unittest
from collections.abc import Iterator
from typing import override

import httpx

from ktest_api import JSONError, Unreachable
from ktest_api.concourse import LogLines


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
        self.assertEqual(list(LogLines(stream(body), 5)), ["a", "bc part1 part2", "d", "e"])

    def test_max_bytes_stops_after_the_line_that_reaches_it(self) -> None:
        events = stream(event("aa\nbb\ncc\ndd\n") + "event: end\ndata: \n\n")
        lines = LogLines(events, 5, max_bytes=6)
        self.assertEqual(list(lines), ["aa", "bb"])
        self.assertTrue(lines.truncated)
        self.assertTrue(events.is_closed)
        whole = LogLines(stream(event("aa\n")), 5, max_bytes=100)
        self.assertEqual(list(whole), ["aa"])
        self.assertFalse(whole.truncated)

    def test_the_limit_reads_nothing_more(self) -> None:
        # _Broken breaks after its first event: a read after the limit would raise Unreachable.
        cut = LogLines(stream(_Broken()), 5, max_bytes=2)
        self.assertEqual(list(cut), ["1"])
        self.assertTrue(cut.truncated)

    def test_a_loop_that_stops_early_is_not_truncated(self) -> None:
        lines = LogLines(stream(event("1\n2\n3\n")), 5)
        self.assertEqual(next(iter(lines)), "1")
        lines.close()
        self.assertFalse(lines.truncated)

    def test_the_stream_closes_when_the_caller_stops(self) -> None:
        events = stream(event("1\n2\n3\n") + "event: end\ndata: \n\n")
        lines = LogLines(events, 5)
        self.assertEqual(next(iter(lines)), "1")
        lines.close()
        self.assertTrue(events.is_closed)

    def test_the_lines_after_the_end_event_are_not_read(self) -> None:
        body = event("x\n") + "event: end\ndata: \n\n" + event("after\n")
        self.assertEqual(list(LogLines(stream(body), 5)), ["x"])

    def test_a_broken_stream_is_unreachable(self) -> None:
        lines = iter(LogLines(stream(_Broken()), 5))
        self.assertEqual(next(lines), "1")
        with self.assertRaisesRegex(Unreachable, "concourse: the log stream: peer closed connection"):
            next(lines)


if __name__ == "__main__":
    unittest.main()


class EventFormTest(unittest.TestCase):
    def test_an_event_of_a_wrong_form_is_json_error(self) -> None:
        for data in ('{"event": "log", "data": "x"}', '"x"', '{"event": "log", "data": {"payload": 5}}'):
            body = f"event: event\ndata: {data}\n\nevent: end\ndata: \n\n"
            with self.subTest(data=data), self.assertRaises(JSONError):
                list(LogLines(stream(body), 5))

    def test_another_event_has_no_payload(self) -> None:
        body = 'event: event\ndata: {"event": "status", "data": {}}\n\n' + event("a\n") + "event: end\ndata: \n\n"
        self.assertEqual(list(LogLines(stream(body), 5)), ["a"])
