"""Concourse: the logs of a build.

    from ktest_api.concourse import Concourse

    ci = Concourse("https://ci.example", username="ktest", password="...")
    ci.build_log("deploy", "unit", build=12)                # all the log of build 12, as one string
    ci.build_log("deploy", "unit", build=12, attempt=2)     # the second rerun of build 12: 12.2
    ci.build_log_tail("deploy", "unit", build=12, lines=200)  # the last 200 lines
    lines = ci.build_log_lines("deploy", "unit", build=12)  # the lines one at a time, as they arrive
    first = list(itertools.islice(lines, 100))              # the first 100 lines; the rest is not read

Concourse sends a log as one stream from its start. A part from the start is quick: stop reading.
The tail reads all the stream, but keeps only the last lines in memory.

The client logs in as a local user (the password grant of the Concourse token endpoint), and sends
the token only to this Concourse. It reads the events of the build and joins the log lines of all
steps in their order. A build that still runs has no end event: the call waits until the build ends
or the timeout of one read expires.
"""

import collections
import contextlib
import json
import urllib.parse

from collections.abc import Generator
from functools import cached_property
from typing import Any

import httpx

from ktest_api import ConcourseError, InvalidValue, JSONError
from ktest_api import _http

# The client ID and secret of fly. Concourse accepts them for the password grant. They are public.
_FLY_CLIENT = ("fly", "Zmx5")
_SCOPE = "openid profile email federated:id groups"


class Concourse:
    """A client for one Concourse team. The client logs in at its first call."""

    def __init__(self, url: str, username: str, password: str, team: str = "main", timeout: float = 60) -> None:
        """Keep the settings. timeout: the seconds for one read. The constructor sends no request. Raises
        nothing."""
        self.url = url.rstrip("/")
        self.username = username
        self.password = password
        self.team = team
        self.timeout = timeout
        self._token = ""

    def build_log(self, pipeline: str, job: str, build: int, attempt: int = 0) -> str | None:
        """All the log text of a build of a job. attempt 0 is the build itself. attempt N is its Nth rerun
        (Concourse names it build.N). For a large log, use build_log_lines() or build_log_tail().

        Returns:
            The log text, or None if the build does not exist (Concourse answers 404 for the build or
            for its events). A build with no log lines gives "".

        Raises:
            ConcourseError: Concourse refuses the login or the call with a code other than 404 (.code).
            JSONError: an answer is not JSON, or has no build id or token.
            Unreachable: Concourse does not answer, or the connection breaks.
            WaitTimeout: Concourse does not answer in time."""
        events = self._events(pipeline, job, build, attempt)
        if events is None:
            return None
        return "".join(_log_payloads(events, self.timeout))

    def build_log_lines(
        self, pipeline: str, job: str, build: int, attempt: int = 0, max_bytes: int | None = None
    ) -> Generator[str, None, None] | None:
        """The log lines of a build, one at a time, without the line end. The lines come as Concourse sends
        them, so the first lines come quickly also for a large log. Stop the loop (or call close()) to
        stop the download. max_bytes: the generator stops after the line that reaches max_bytes (each
        line counts its UTF-8 bytes and 1 for the line end), and stops the download. A caller that counts
        the same way gets max_bytes or more only if the log is that long.

        Returns:
            A generator of the lines, or None if the build does not exist (Concourse answers 404 for the
            build or for its events). The call reads the build and opens the stream before it returns.

        Raises:
            InvalidValue: max_bytes is less than 1. Nothing is sent.
            ConcourseError: Concourse refuses the login or the call with a code other than 404 (.code).
            JSONError: an answer is not JSON, or has no build id or token. Also during the loop.
            Unreachable: Concourse does not answer. Also during the loop, if the connection breaks.
            WaitTimeout: Concourse does not answer in time. Also during the loop."""
        if max_bytes is not None and max_bytes < 1:
            raise InvalidValue(f"build_log_lines: max_bytes must be 1 or more, not {max_bytes}")
        events = self._events(pipeline, job, build, attempt)
        return _log_lines(events, self.timeout, max_bytes) if events is not None else None

    def build_log_tail(
        self, pipeline: str, job: str, build: int, attempt: int = 0, lines: int = 200
    ) -> list[str] | None:
        """The last lines of the log of a build. It reads all the log, but keeps only `lines` lines in memory.

        Returns:
            The lines, without the line end, or None if the build does not exist (Concourse answers 404
            for the build or for its events). lines=0 gives [].

        Raises:
            InvalidValue: lines is less than 0. Nothing is sent.
            ConcourseError: Concourse refuses the login or the call with a code other than 404 (.code).
            JSONError: an answer is not JSON, or has no build id or token.
            Unreachable: Concourse does not answer, or the connection breaks.
            WaitTimeout: Concourse does not answer in time."""
        if lines < 0:
            raise InvalidValue(f"build_log_tail: lines must be 0 or more, not {lines}")
        found = self.build_log_lines(pipeline, job, build, attempt)
        return list(collections.deque(found, maxlen=lines)) if found is not None else None

    @cached_property
    def _client(self) -> httpx.Client:
        """Returns the httpx client of this Concourse, made at the first call. Raises nothing."""
        return _http.client(self.timeout)

    def _events(self, pipeline: str, job: str, build: int, attempt: int) -> httpx.Response | None:
        """Returns the open event stream of a build, or None if Concourse answers 404 for the build or for
        its events. Raises ConcourseError if Concourse refuses the login or a call (not 404); JSONError if
        an answer is not JSON or has no build id or token; Unreachable if Concourse does not answer or the
        connection breaks; WaitTimeout if an answer does not come in time."""
        name = str(build) if attempt == 0 else f"{build}.{attempt}"
        team, pipeline, job, name = (urllib.parse.quote(p, safe="") for p in (self.team, pipeline, job, name))
        path = f"/api/v1/teams/{team}/pipelines/{pipeline}/jobs/{job}/builds/{name}"
        res = self._get(path)
        if res is None:
            return None
        what = f"concourse {self.url}: build {name}"
        build_id = int(_field(_json(res.text, what), "id", int, what))
        return self._get(f"/api/v1/builds/{build_id}/events", accept="text/event-stream", stream=True)

    def _get(self, path: str, accept: str = "application/json", stream: bool = False) -> httpx.Response | None:
        """GET a path with the token, and log in first if there is no token. Returns the answer, or None if
        Concourse answers 404. With stream=True, the body is not read yet: the caller closes the answer.
        Raises ConcourseError if Concourse refuses the login or the call (not 404); JSONError if the login
        answer is not JSON or has no token; Unreachable if Concourse does not answer; WaitTimeout if the
        answer does not come in `timeout`."""
        headers = {"Accept": accept, "Authorization": "Bearer " + self._login()}
        with _http.errors(f"concourse {self.url}: GET {path}", self.timeout, ConcourseError):
            res = self._client.send(self._client.build_request("GET", self.url + path, headers=headers), stream=stream)
            if res.status_code == 404:
                res.close()
                return None
            _http.check(res)
            return res

    def _login(self) -> str:
        """Returns the access token. The first call gets it with the password grant; later calls return
        the kept token. Raises ConcourseError if Concourse refuses the login (.code); JSONError if the
        answer is not JSON or has no access_token; Unreachable if Concourse does not answer; WaitTimeout if
        the answer does not come in `timeout`."""
        if self._token:
            return self._token
        form = {"grant_type": "password", "username": self.username, "password": self.password, "scope": _SCOPE}
        what = f"concourse {self.url}: login as {self.username}"
        with _http.errors(what, self.timeout, ConcourseError):
            res = self._client.post(self.url + "/sky/issuer/token", data=form, auth=_FLY_CLIENT)
            _http.check(res)
        answer = _json(res.text, what)
        # The API refuses the ID token (Concourse 7.11).
        self._token = str(_field(answer, "access_token", str, what))
        return self._token


def _log_payloads(events: httpx.Response, timeout: float) -> Generator[str, None, None]:
    """Yields the payloads of the log events of a server-sent event stream, up to the end event or the
    end of the stream. A payload is a part of the log: it can have many lines, or a part of one line.
    It closes the stream at the end, or when the caller stops the loop. Returns nothing at the end.
    Raises JSONError if the data of an event is not JSON; WaitTimeout if a read runs out of time;
    Unreachable if the connection breaks; ConcourseError if the stream has a wrong form."""
    event = ""
    with contextlib.closing(events), _http.errors("concourse: the log stream", timeout, ConcourseError):
        for line in events.iter_lines():
            if line.startswith("event:"):
                event = line[6:].strip()
                if event == "end":
                    return
            elif line.startswith("data:") and event == "event":
                data = _json(line[5:], "concourse: an event of the log stream")
                if isinstance(data, dict) and data.get("event") == "log":
                    yield str((data.get("data") or {}).get("payload") or "")


def _log_lines(events: httpx.Response, timeout: float, max_bytes: int | None = None) -> Generator[str, None, None]:
    """Yields the log lines of an event stream, without the line end. With max_bytes, it stops after the
    line that reaches max_bytes. The stream closes at the end, or when the caller stops the loop. Returns
    nothing at the end. Raises what _log_payloads raises: JSONError, WaitTimeout, Unreachable or
    ConcourseError."""
    payloads = _log_payloads(events, timeout)
    size = 0
    with contextlib.closing(payloads):
        rest = ""
        for payload in payloads:
            *done, rest = (rest + payload).split("\n")
            for line in done:
                yield line
                size += len(line.encode()) + 1
                if max_bytes is not None and size >= max_bytes:
                    return
        if rest:
            yield rest


__all__ = ["Concourse"]


def _json(text: str, what: str) -> Any:
    """Returns the JSON value of the text. Raises JSONError if it is not JSON."""
    try:
        return json.loads(text)
    except ValueError as e:
        raise JSONError(f"{what}: the answer is not JSON: {e}: {text[:200]!r}") from e


def _field(answer: Any, key: str, kind: type, what: str) -> Any:
    """Returns the field `key` of a JSON answer. Raises JSONError if the answer is not an object, or the
    field is missing or of another type."""
    value = answer.get(key) if isinstance(answer, dict) else None
    if not isinstance(value, kind):
        raise JSONError(f"{what}: the answer has no {key}")
    return value
