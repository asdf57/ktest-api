"""The Concourse client reads the log lines from the event stream of a build."""

import io
import json
import unittest

from ktest_api.concourse import _log_lines


def event(payload: str) -> str:
    return "event: event\ndata: " + json.dumps({"event": "log", "data": {"payload": payload}}) + "\n\n"


class ConcourseTest(unittest.TestCase):
    def test_a_payload_can_have_many_lines_or_a_part_of_one(self) -> None:
        body = event("a\nb") + event("c part1") + event(" part2\nd\n") + event("e") + "event: end\ndata: \n\n"
        self.assertEqual(list(_log_lines(io.BytesIO(body.encode()))), ["a", "bc part1 part2", "d", "e"])

    def test_the_stream_closes_when_the_caller_stops(self) -> None:
        stream = io.BytesIO((event("1\n2\n3\n") + "event: end\ndata: \n\n").encode())
        lines = _log_lines(stream)
        self.assertEqual(next(lines), "1")
        lines.close()
        self.assertTrue(stream.closed)

    def test_the_lines_after_the_end_event_are_not_read(self) -> None:
        body = event("x\n") + "event: end\ndata: \n\n" + event("after\n")
        self.assertEqual(list(_log_lines(io.BytesIO(body.encode()))), ["x"])


if __name__ == "__main__":
    unittest.main()
