"""Concourse: the builds of a job and the logs of a build.

    from ktest_api.concourse import Concourse

    ci = Concourse("https://ci.example", username="ktest", password="...")
    ci.builds("deploy", "unit", limit=10)                   # the newest 10 builds of the job
    ci.build_log("deploy", "unit", build=12)                # all the log of build 12, as one string
    ci.build_log("deploy", "unit", build=12, attempt=2)     # the second rerun of build 12: 12.2
    ci.build_log_tail("deploy", "unit", build=12, tail=200)   # the last 200 lines
    lines = ci.build_log_lines("deploy", "unit", build=12)  # the lines one at a time, as they arrive
    first = list(itertools.islice(lines, 100))              # the first 100 lines
    lines.close()                                           # stop the download: the rest is not read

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
from collections.abc import Generator, Iterator
from dataclasses import dataclass, field
from functools import cached_property
from typing import Any

import httpx

from ktest_api import ConcourseError, InvalidValue, Items, JSONError, _http, _values
from ktest_api._json import field_dict, field_int, json_object
from ktest_api._util import Duration, raw_data, seconds

# The client ID and secret of fly. Concourse accepts them for the password grant. They are public.
_FLY_CLIENT = ("fly", "Zmx5")
_SCOPE = "openid profile email federated:id groups"
MAX_NAME = 1024  # the most characters of a pipeline or a job name: a longer name makes a URL that httpx refuses


@dataclass(frozen=True)
class Build:
    """A build of a Concourse job."""

    id: int  # the ID of the build in Concourse
    name: str  # the number of the build in the job, as in the UI: "12", or "12.1" for a rerun
    status: str  # "pending", "started", "succeeded", "failed", "errored" or "aborted"
    start_time: int | None  # Unix seconds; None if the build did not start
    end_time: int | None  # Unix seconds; None if the build did not end
    team: str
    pipeline: str
    job: str
    raw: dict[str, Any] | None = field(default=None, compare=False, repr=False)  # the object of Concourse

    @classmethod
    def from_raw(cls, obj: dict[str, Any], raw: bool = False) -> "Build":
        """The build of an object of the Concourse API.
        raw=True: .raw holds the object. Else .raw is None.

        Returns:
            The Build. A missing text is "". A missing time is None.

        Raises:
            JSONError: the object is not a JSON object, has no id, or a number has a wrong type."""
        json_object(obj, "concourse: build")
        what = f"concourse: build {str(obj.get('name') or '?')[:50]}"
        if obj.get("id") is None:
            raise JSONError(f"{what}: the build has no id")
        start, end = obj.get("start_time"), obj.get("end_time")
        return cls(
            id=field_int(obj.get("id"), what, "id"),
            name=str(obj.get("name") or ""),
            status=str(obj.get("status") or ""),
            start_time=field_int(start, what, "start_time") if start is not None else None,
            end_time=field_int(end, what, "end_time") if end is not None else None,
            team=str(obj.get("team_name") or ""),
            pipeline=str(obj.get("pipeline_name") or ""),
            job=str(obj.get("job_name") or ""),
            raw=raw_data(raw, obj),
        )


class Concourse:
    """A client for one Concourse team. The client logs in at its first call."""

    def __init__(self, url: str, username: str, password: str, team: str = "main", timeout: Duration = 60) -> None:
        """Keep the settings. timeout: the time for one read, a duration ("1m" or seconds). The constructor
        sends no request.

        Raises:
            InvalidValue: timeout is not a duration.
            TypeError: url, username, password or team is not a str, or timeout is not a str or a number."""
        self.url = _values.text(url, "url").rstrip("/")
        self.username = _values.text(username, "username")
        self.password = _values.text(password, "password")
        _segment(team, "team")
        self.team = team
        self.timeout = seconds(timeout)
        self._token = ""

    def builds(self, pipeline: str, job: str, limit: int | None = None, raw: bool = False) -> "Items[Build] | None":
        """The builds of a job of the team, newest first: GET
        /api/v1/teams/<team>/pipelines/<pipeline>/jobs/<job>/builds. With limit, the method asks for one build
        more (?limit=<limit + 1>) and gives at most limit builds. Without limit, Concourse uses its default page
        size.
        raw=True: .raw holds the object of Concourse. Else .raw is None.

        Returns:
            The builds, as Items, or None if the pipeline or the job does not exist (Concourse answers
            404). A job with no builds gives []. .truncated is True if limit cut the list (Concourse sent
            the build more), else False.

        Raises:
            InvalidValue: limit is less than 1, or the pipeline or the job name is empty, ".", "..", longer than
                MAX_NAME, or has a NUL or a lone surrogate. Nothing is sent.
            TypeError: the pipeline or the job is not a str, limit is not an int, or raw is not a bool. Nothing
                is sent.
            ConcourseError: Concourse refuses the login or the call with a code other than 404 (.code).
            JSONError: an answer is not JSON, the list has a wrong form, a build has no id or a number of a
                wrong type, or the login answer has no token.
            Unreachable: Concourse does not answer.
            WaitTimeout: Concourse does not answer in time."""
        _values.optional_count(limit, "limit")
        _values.boolean(raw, "raw")
        pipeline, job = _segment(pipeline, "pipeline"), _segment(job, "job")
        team = urllib.parse.quote(self.team, safe="")
        path = f"/api/v1/teams/{team}/pipelines/{pipeline}/jobs/{job}/builds"
        res = self._get(path + (f"?limit={limit + 1}" if limit is not None else ""))
        if res is None:
            return None
        what = f"concourse {self.url}: GET {path}"
        found = _json(res.text, what)
        if not isinstance(found, list) or not all(isinstance(b, dict) for b in found):
            raise JSONError(f"{what}: the answer is not a list of builds: {res.text[:200]!r}")
        builds = [Build.from_raw(b, raw) for b in found]
        if limit is None or len(builds) <= limit:
            return Items(builds, truncated=False)
        return Items(builds[:limit], truncated=True)

    def build_log(self, pipeline: str, job: str, build: int, attempt: int = 0) -> str | None:
        """All the log text of a build of a job. attempt 0 is the build itself. attempt N is its Nth rerun
        (Concourse names it build.N). For a large log, use build_log_lines() or build_log_tail().

        Returns:
            The log text, or None if the build does not exist (Concourse answers 404 for the build or
            for its events). A build with no log lines gives "".

        Raises:
            InvalidValue: the pipeline or the job name is empty, ".", "..", longer than MAX_NAME, or has a
                NUL or a lone surrogate, the build is less than 1, or the attempt is less than 0. Nothing is
                sent.
            TypeError: the pipeline or the job is not a str, or the build or the attempt is not an int.
                Nothing is sent.
            ConcourseError: Concourse refuses the login or the call with a code other than 404 (.code), or the
                event stream has a wrong form.
            JSONError: an answer or the data of a log event is not JSON, or an answer has no build id or
                token.
            Unreachable: Concourse does not answer, or the connection breaks.
            WaitTimeout: Concourse does not answer in time."""
        events = self._events(pipeline, job, build, attempt)
        if events is None:
            return None
        return "".join(_log_payloads(events))

    def build_log_lines(
        self, pipeline: str, job: str, build: int, attempt: int = 0, max_bytes: int | None = None
    ) -> "LogLines | None":
        """The log lines of a build, one at a time, without the line end. The lines come as Concourse sends
        them, so the first lines come quickly also for a large log. Call close() to stop the download.

        max_bytes: the lines stop after the line that goes over max_bytes, and the download stops. See
        LogLines for the count of the bytes and for truncated.

        Returns:
            The LogLines, or None if the build does not exist (Concourse answers 404 for the build or for
            its events). The call reads the build and opens the stream before it returns.

        Raises:
            InvalidValue: max_bytes is less than 1, the pipeline or the job name is empty, ".", "..", longer
                than MAX_NAME, or has a NUL or a lone surrogate, the build is less than 1, or the attempt is
                less than 0. Nothing is sent.
            TypeError: the pipeline or the job is not a str, or the build, the attempt or max_bytes is not
                an int. Nothing is sent.
            ConcourseError: Concourse refuses the login or the call with a code other than 404 (.code), or the
                event stream has a wrong form. Also during the loop.
            JSONError: an answer or the data of a log event is not JSON, or an answer has no build id or
                token. Also during the loop.
            Unreachable: Concourse does not answer. Also during the loop, if the connection breaks.
            WaitTimeout: Concourse does not answer in time. Also during the loop."""
        _values.optional_count(max_bytes, "max_bytes")
        events = self._events(pipeline, job, build, attempt)
        return LogLines(events, self.timeout, max_bytes) if events is not None else None

    def build_log_tail(
        self, pipeline: str, job: str, build: int, attempt: int = 0, tail: int | None = None
    ) -> list[str] | None:
        """The last `tail` lines of the log of a build (None: each line). It reads all the log, but keeps
        only `tail` lines in memory.

        Returns:
            The lines, without the line end, or None if the build does not exist (Concourse answers 404
            for the build or for its events).

        Raises:
            InvalidValue: tail is less than 1, the pipeline or the job name is empty, ".", "..", longer than
                MAX_NAME, or has a NUL or a lone surrogate, the build is less than 1, or the attempt is less
                than 0. Nothing is sent.
            TypeError: the pipeline or the job is not a str, or the build, the attempt or tail is not an int.
                Nothing is sent.
            ConcourseError: Concourse refuses the login or the call with a code other than 404 (.code), or the
                event stream has a wrong form.
            JSONError: an answer or the data of a log event is not JSON, or an answer has no build id or
                token.
            Unreachable: Concourse does not answer, or the connection breaks.
            WaitTimeout: Concourse does not answer in time."""
        _values.optional_count(tail, "tail")
        found = self.build_log_lines(pipeline, job, build, attempt)
        return list(collections.deque(found, maxlen=tail)) if found is not None else None

    @cached_property
    def _client(self) -> httpx.Client:
        """Returns the httpx client of this Concourse, made at the first call. Raises nothing."""
        return _http.client(self.timeout)

    def _events(self, pipeline: str, job: str, build: int, attempt: int) -> httpx.Response | None:
        """Returns the open event stream of a build, or None if Concourse answers 404 for the build or for
        its events. Raises InvalidValue or TypeError as _segment() does, and for a build or an attempt that is not
        an int or is too small, before a request. Raises
        ConcourseError if Concourse refuses the login or a call (not 404); JSONError if an answer is not JSON
        or has no build id or token; Unreachable if Concourse does not answer or the connection breaks;
        WaitTimeout if an answer does not come in time."""
        pipeline, job = _segment(pipeline, "pipeline"), _segment(job, "job")
        _values.count(build, "build")
        _values.count(attempt, "attempt", minimum=0)
        name = str(build) if attempt == 0 else f"{build}.{attempt}"
        team, name = (urllib.parse.quote(p, safe="") for p in (self.team, name))
        path = f"/api/v1/teams/{team}/pipelines/{pipeline}/jobs/{job}/builds/{name}"
        res = self._get(path)
        if res is None:
            return None
        what = f"concourse {self.url}: build {name}"
        build_id = int(_field(_json(res.text, what), "id", int, what))
        return self._get(f"/api/v1/builds/{build_id}/events", accept="text/event-stream", stream=True)

    def _get(self, path: str, accept: str = "application/json", stream: bool = False) -> httpx.Response | None:
        """GET a path with the token, and log in first if there is no token. Returns the answer, or None if
        Concourse answers 404. With stream=True, the method does not read the body: the caller closes the answer.
        Raises ConcourseError if Concourse refuses the login or the call (not 404); JSONError if the login
        answer is not JSON or has no token; Unreachable if Concourse does not answer; WaitTimeout if the
        answer does not come in `timeout`."""
        headers = {"Accept": accept, "Authorization": "Bearer " + self._login()}
        with _http.errors(f"concourse {self.url}: GET {path}", ConcourseError):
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
        with _http.errors(what, ConcourseError):
            res = self._client.post(self.url + "/sky/issuer/token", data=form, auth=_FLY_CLIENT)
            _http.check(res)
        answer = _json(res.text, what)
        # The API refuses the ID token (Concourse 7.11).
        token = str(_field(answer, "access_token", str, what))
        if not token:
            raise JSONError(f"{what}: the answer has an empty access_token")
        self._token = token
        return self._token


def _log_payloads(events: httpx.Response) -> Generator[str, None, None]:
    """Yields the payloads of the log events of a server-sent event stream, up to the end event or the
    end of the stream. A payload is a part of the log: it can have many lines, or a part of one line.
    It closes the stream at the end, or when the caller stops the loop. Returns nothing at the end.
    Raises JSONError if the data of an event is not a JSON object, or a log event has no payload; WaitTimeout
    if a read runs out of time; Unreachable if the connection breaks; ConcourseError if the stream has a wrong
    form."""
    event = ""
    with contextlib.closing(events), _http.errors("concourse: the log stream", ConcourseError):
        for line in events.iter_lines():
            if line.startswith("event:"):
                event = line[6:].strip()
                if event == "end":
                    return
            elif line.startswith("data:") and event == "event":
                yield from _log_payload(_json(line[5:], "concourse: an event of the log stream"))


def _log_payload(data: Any) -> list[str]:
    """Returns the payload of one event of the log stream as a list: [payload] for a log event, [] for another
    event. Raises JSONError if the event is not an object, or a log event has no data object with a str
    payload."""
    what = "concourse: an event of the log stream"
    if not isinstance(data, dict):
        raise JSONError(f"{what}: not a JSON object: {str(data)[:200]!r}")
    if data.get("event") != "log":
        return []
    payload = field_dict(data, what, "data").get("payload")
    if not isinstance(payload, str):
        raise JSONError(f"{what}: a log event has no payload: {str(data)[:200]!r}")
    return [payload]


class LogLines:
    """The log lines of a build, from Concourse.build_log_lines(). Iterate over it once: each line comes
    when it arrives, without the line end.

    - close() stops the download. The end of the loop and the end of the log also stop it.
    - max_bytes: each line counts its UTF-8 bytes and 1 for the line end. The lines stop after the line
      that goes over max_bytes. Thus the lines can have some bytes more than max_bytes: the last line is
      complete.
    - truncated is True if the log has more than max_bytes bytes: max_bytes stopped the lines. A log of
      exactly max_bytes bytes gives False. It is valid after the loop. The read does not wait for more text
      after the line that goes over the limit. A loop that the caller stops early does not set it."""

    def __init__(self, events: httpx.Response, timeout: float, max_bytes: int | None = None) -> None:
        """Keep the open event stream. timeout: the seconds for one read. It reads nothing. Raises nothing."""
        self.timeout = timeout
        self.max_bytes = max_bytes
        self.truncated = False
        self._events = events
        self._lines = self._read(events)

    def __iter__(self) -> Iterator[str]:
        """The lines, one at a time.

        Returns:
            The iterator of the lines. Iterate over it once.

        Raises:
            JSONError: the data of an event is not JSON. During the loop.
            ConcourseError: the stream has a wrong form. During the loop.
            Unreachable: the connection breaks. During the loop.
            WaitTimeout: a read runs out of time. During the loop."""
        return self._lines

    def close(self) -> None:
        """Stop the download, and close the stream.

        Raises:
            Nothing."""
        self._lines.close()
        self._events.close()

    def _read(self, events: httpx.Response) -> Generator[str, None, None]:
        """Yields the lines of the event stream. With max_bytes, it stops after the line that goes over
        max_bytes, and sets truncated. It reads nothing after the limit: a build that still runs would
        block the read. It closes the stream at the end, or when the caller stops. Returns nothing at the
        end.

        Raises what _log_payloads raises: JSONError, WaitTimeout, Unreachable or
        ConcourseError."""
        payloads = _log_payloads(events)
        size = 0
        with contextlib.closing(payloads):
            rest = ""
            for payload in payloads:
                *done, rest = (rest + payload).split("\n")
                for line in done:
                    yield line
                    size += len(line.encode()) + 1
                    if self.max_bytes is not None and size > self.max_bytes:
                        self.truncated = True
                        return
            if rest:
                yield rest
                size += len(rest.encode())
                if self.max_bytes is not None and size > self.max_bytes:
                    self.truncated = True


__all__ = ["Build", "Concourse", "LogLines"]


def _segment(name: str, what: str) -> str:
    """Returns a pipeline or a job name as one segment of a request path: quote() encodes each "/". `what`
    names the value in the message.

    Raises:
        InvalidValue: the name is empty, ".", "..", longer than MAX_NAME, or has a NUL or a lone surrogate.
            quote() keeps "." and "..", and these change the request path.
        TypeError: the name is not a str."""
    _values.plain_text(name, f"the {what}")
    if name in ("", ".", "..") or len(name) > MAX_NAME:
        raise InvalidValue(f"{name[:100]!r} is not a {what} name: give 1 to {MAX_NAME} characters, not '.' or '..'")
    return urllib.parse.quote(name, safe="")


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
    if (kind is int and isinstance(value, bool)) or not isinstance(value, kind):
        raise JSONError(f"{what}: the answer has no {key}")
    return value
