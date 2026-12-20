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

import base64
import collections
import http.client
import json
import urllib.error
import urllib.parse
import urllib.request

from collections.abc import Generator
from typing import Any

from ktest_api import ConcourseError, Error, InvalidValue, JSONError, Unreachable, WaitResult, WaitTimeout

# The client ID and secret of fly. Concourse accepts them for the password grant. They are public.
_FLY_CLIENT = "Basic " + base64.b64encode(b"fly:Zmx5").decode()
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
            ConcourseError: Concourse refuses the login or the call with a code other than 404 (.code),
                or the stream breaks.
            JSONError: an answer is not JSON, or has no build id or token.
            Unreachable: Concourse does not answer.
            WaitTimeout: Concourse does not answer in time."""
        events = self._events(pipeline, job, build, attempt)
        if events is None:
            return None
        with events:
            return "".join(_log_payloads(events))

    def build_log_lines(
        self, pipeline: str, job: str, build: int, attempt: int = 0
    ) -> Generator[str, None, None] | None:
        """The log lines of a build, one at a time, without the line end. The lines come as Concourse sends
        them, so the first lines come quickly also for a large log. Stop the loop (or call close()) to
        stop the download.

        Returns:
            A generator of the lines, or None if the build does not exist (Concourse answers 404 for the
            build or for its events). The call reads the build and opens the stream before it returns.

        Raises:
            ConcourseError: Concourse refuses the login or the call with a code other than 404 (.code).
                Also during the loop, if the stream breaks.
            JSONError: an answer is not JSON, or has no build id or token. Also during the loop.
            Unreachable: Concourse does not answer.
            WaitTimeout: Concourse does not answer in time. Also during the loop."""
        events = self._events(pipeline, job, build, attempt)
        return _log_lines(events) if events is not None else None

    def build_log_tail(
        self, pipeline: str, job: str, build: int, attempt: int = 0, lines: int = 200
    ) -> list[str] | None:
        """The last lines of the log of a build. It reads all the log, but keeps only `lines` lines in memory.

        Returns:
            The lines, without the line end, or None if the build does not exist (Concourse answers 404
            for the build or for its events). lines=0 gives [].

        Raises:
            InvalidValue: lines is less than 0. Nothing is sent.
            ConcourseError: Concourse refuses the login or the call with a code other than 404 (.code),
                or the stream breaks.
            JSONError: an answer is not JSON, or has no build id or token.
            Unreachable: Concourse does not answer.
            WaitTimeout: Concourse does not answer in time."""
        if lines < 0:
            raise InvalidValue(f"build_log_tail: lines must be 0 or more, not {lines}")
        found = self.build_log_lines(pipeline, job, build, attempt)
        return list(collections.deque(found, maxlen=lines)) if found is not None else None

    def _events(self, pipeline: str, job: str, build: int, attempt: int) -> http.client.HTTPResponse | None:
        """Returns the open event stream of a build, or None if Concourse answers 404 for the build or for
        its events. Raises ConcourseError if Concourse refuses the login or a call (not 404), or an answer
        breaks; JSONError if an answer is not JSON or has no build id or token; Unreachable if Concourse
        does not answer; WaitTimeout if an answer does not come in time."""
        name = str(build) if attempt == 0 else f"{build}.{attempt}"
        team, pipeline, job, name = (urllib.parse.quote(p, safe="") for p in (self.team, pipeline, job, name))
        path = f"/api/v1/teams/{team}/pipelines/{pipeline}/jobs/{job}/builds/{name}"
        res = self._get(path)
        if res is None:
            return None
        with res:
            what = f"concourse {self.url}: build {name}"
            build_id = int(_field(_json(_read(res, what), what), "id", int, what))
        return self._get(f"/api/v1/builds/{build_id}/events", accept="text/event-stream")

    def _get(self, path: str, accept: str = "application/json") -> http.client.HTTPResponse | None:
        """GET a path with the token, and log in first if there is no token. Returns the open response,
        or None if Concourse answers 404. Raises ConcourseError if Concourse refuses the login or the call
        (not 404); JSONError if the login answer is not JSON or has no token; Unreachable if Concourse does
        not answer; WaitTimeout if the answer does not come in `timeout`."""
        req = urllib.request.Request(self.url + path, headers={"Accept": accept})
        req.add_unredirected_header("Authorization", "Bearer " + self._login())
        try:
            res = urllib.request.urlopen(req, timeout=self.timeout)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            body = e.read(300).decode(errors="replace").strip()
            raise ConcourseError(
                f"concourse {self.url}: GET {path}: {e.code} {e.reason}: {body or 'no message'}", e.code
            ) from e
        except OSError as e:  # URLError is an OSError
            raise _no_answer(f"concourse {self.url}: GET {path}", e, self.timeout) from e
        assert isinstance(res, http.client.HTTPResponse)
        return res

    def _login(self) -> str:
        """Returns the access token. The first call gets it with the password grant; later calls return
        the kept token. Raises ConcourseError if Concourse refuses the login (.code); JSONError if the
        answer is not JSON or has no access_token; Unreachable if Concourse does not answer; WaitTimeout if
        the answer does not come in `timeout`."""
        if self._token:
            return self._token
        form = urllib.parse.urlencode(
            {"grant_type": "password", "username": self.username, "password": self.password, "scope": _SCOPE}
        ).encode()
        req = urllib.request.Request(
            self.url + "/sky/issuer/token",
            data=form,
            headers={"Authorization": _FLY_CLIENT, "Content-Type": "application/x-www-form-urlencoded"},
        )
        what = f"concourse {self.url}: login as {self.username}"
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as res:
                text = res.read().decode(errors="replace")
        except urllib.error.HTTPError as e:
            body = e.read(300).decode(errors="replace").strip()
            raise ConcourseError(f"{what}: {e.code} {e.reason}: {body or 'no message'}", e.code) from e
        except OSError as e:  # URLError is an OSError
            raise _no_answer(what, e, self.timeout) from e
        answer = _json(text, what)
        # The API refuses the ID token (Concourse 7.11).
        self._token = str(_field(answer, "access_token", str, f"concourse {self.url}: login as {self.username}"))
        return self._token


def _log_payloads(stream: Any) -> Generator[str, None, None]:
    """Yields the payloads of the log events of a server-sent event stream, up to the end event or the
    end of the stream. A payload is a part of the log: it can have many lines, or a part of one line.
    Returns nothing at the end. Raises JSONError if the data of an event is not JSON; WaitTimeout if a
    read runs out of time; ConcourseError if the stream breaks."""
    event = ""
    try:
        for raw in stream:
            line = raw.decode(errors="replace").rstrip("\r\n")
            if line.startswith("event:"):
                event = line[6:].strip()
                if event == "end":
                    return
            elif line.startswith("data:") and event == "event":
                data = _json(line[5:], "concourse: an event of the log stream")
                if isinstance(data, dict) and data.get("event") == "log":
                    yield str((data.get("data") or {}).get("payload") or "")
    except TimeoutError as e:
        raise WaitTimeout("concourse: the next part of the log stream", WaitResult(False, 0.0, str(e))) from e
    except (OSError, http.client.HTTPException) as e:
        raise ConcourseError(f"concourse: the log stream broke: {e}") from e


def _log_lines(stream: Any) -> Generator[str, None, None]:
    """Yields the log lines of an event stream, without the line end. It closes the stream at the end, or
    when the caller stops the loop. Returns nothing at the end. Raises what _log_payloads raises:
    JSONError, WaitTimeout or ConcourseError."""
    with stream:
        rest = ""
        for payload in _log_payloads(stream):
            *done, rest = (rest + payload).split("\n")
            yield from done
        if rest:
            yield rest


__all__ = ["Concourse"]


def _read(res: http.client.HTTPResponse, what: str) -> str:
    """Returns the body of an answer as text. Raises WaitTimeout if the read runs out of time, and
    ConcourseError if the connection breaks."""
    try:
        return res.read().decode(errors="replace")
    except TimeoutError as e:
        raise WaitTimeout(f"{what}: the answer", WaitResult(False, 0.0, str(e))) from e
    except (OSError, http.client.HTTPException) as e:
        raise ConcourseError(f"{what}: the answer broke: {e}") from e


def _json(text: str, what: str) -> Any:
    """Returns the JSON value of the text. Raises JSONError if it is not JSON."""
    try:
        return json.loads(text)
    except ValueError as e:
        raise JSONError(f"{what}: the answer is not JSON: {e}: {text[:200]!r}") from e


def _no_answer(what: str, e: OSError, timeout: float) -> Error:
    """Returns the error for a request with no HTTP answer: WaitTimeout if the time ran out, Unreachable
    for each other cause (connection, DNS, TLS). It returns the error and raises nothing."""
    if isinstance(e, TimeoutError) or isinstance(getattr(e, "reason", None), TimeoutError):
        return WaitTimeout(f"{what}: an answer", WaitResult(False, timeout, str(e)))
    return Unreachable(f"{what}: {e}")


def _field(answer: Any, key: str, kind: type, what: str) -> Any:
    """Returns the field `key` of a JSON answer. Raises JSONError if the answer is not an object, or the
    field is missing or of another type."""
    value = answer.get(key) if isinstance(answer, dict) else None
    if not isinstance(value, kind):
        raise JSONError(f"{what}: the answer has no {key}")
    return value
