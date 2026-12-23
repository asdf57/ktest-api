"""The change of httpx errors to the errors of ktest-api (ktest_api._http), against httpx.MockTransport."""

import functools
import time
import unittest
from collections.abc import Callable

import httpx

from ktest_api import DebError, Unreachable, WaitTimeout, _http


def get(answer: Callable[[httpx.Request], httpx.Response]) -> None:
    """GET a URL of a fake server that gives the answer, in the errors() block of a client."""
    with _http.errors("GET http://repo.test/x", DebError):
        with httpx.Client(transport=httpx.MockTransport(answer)) as client:
            _http.check(client.get("http://repo.test/x"))


def raises(e: Exception) -> Callable[[httpx.Request], httpx.Response]:
    """An answer that raises the exception."""
    return functools.partial(_throw, e)


def _throw(e: Exception, _request: httpx.Request) -> httpx.Response:
    raise e


class ErrorsTest(unittest.TestCase):
    def test_a_refusal_keeps_the_code_and_the_body(self) -> None:
        with self.assertRaisesRegex(DebError, r"GET http://repo.test/x: 503 Service Unavailable: busy") as caught:
            get(lambda _: httpx.Response(503, text="busy"))
        self.assertEqual(caught.exception.code, 503)
        self.assertIsInstance(caught.exception.__cause__, httpx.HTTPStatusError)

    def test_a_refusal_with_no_body(self) -> None:
        with self.assertRaisesRegex(DebError, "403 Forbidden: no message"):
            get(lambda _: httpx.Response(403))

    def test_no_answer_in_time_is_wait_timeout(self) -> None:
        with self.assertRaisesRegex(WaitTimeout, "GET http://repo.test/x: an answer not reached"):
            get(raises(httpx.ReadTimeout("timed out")))

    def test_wait_timeout_records_actual_elapsed_time(self) -> None:
        def slow_timeout(_request: httpx.Request) -> httpx.Response:
            time.sleep(0.05)
            raise httpx.ReadTimeout("timed out")

        with self.assertRaises(WaitTimeout) as caught:
            get(slow_timeout)
        self.assertGreaterEqual(caught.exception.result.elapsed, 0.03)
        self.assertLess(caught.exception.result.elapsed, 1.0)

    def test_no_connection_is_unreachable(self) -> None:
        for e in (httpx.ConnectError("refused"), httpx.RemoteProtocolError(""), httpx.ReadError("reset")):
            with self.subTest(e=e), self.assertRaisesRegex(Unreachable, "GET http://repo.test/x: .+"):
                get(raises(e))

    def test_an_answer_of_a_wrong_form_has_the_code_0(self) -> None:
        gzip = {"Content-Encoding": "gzip"}
        with self.assertRaisesRegex(DebError, "GET http://repo.test/x: .+") as caught:
            get(lambda _: httpx.Response(200, headers=gzip, stream=httpx.ByteStream(b"not gzip")))
        self.assertEqual(caught.exception.code, 0)


if __name__ == "__main__":
    unittest.main()
