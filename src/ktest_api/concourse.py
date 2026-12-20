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

from ktest_api import Error, JSONError

# The client ID and secret of fly. Concourse accepts them for the password grant. They are public.
_FLY_CLIENT = "Basic " + base64.b64encode(b"fly:Zmx5").decode()
_SCOPE = "openid profile email federated:id groups"


class Concourse:
    """A client for one Concourse team. The constructor logs in at the first call."""

    def __init__(self, url: str, username: str, password: str, team: str = "main", timeout: float = 60) -> None:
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
            The log text, or None if the build does not exist.

        Raises:
            Error: the login fails, or Concourse does not answer or refuses the call.
            JSONError: the build has no id."""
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
            The lines, or None if the build does not exist.

        Raises:
            Error: the login fails, or Concourse does not answer or refuses the call. Also during the
                loop, if the stream breaks.
            JSONError: the build has no id."""
        events = self._events(pipeline, job, build, attempt)
        return _log_lines(events) if events is not None else None

    def build_log_tail(
        self, pipeline: str, job: str, build: int, attempt: int = 0, lines: int = 200
    ) -> list[str] | None:
        """The last lines of the log of a build. It reads all the log, but keeps only `lines` lines in memory.

        Returns:
            The lines, without the line end, or None if the build does not exist.

        Raises:
            Error: the login fails, or Concourse does not answer or refuses the call.
            JSONError: the build has no id."""
        found = self.build_log_lines(pipeline, job, build, attempt)
        return list(collections.deque(found, maxlen=lines)) if found is not None else None

    def _events(self, pipeline: str, job: str, build: int, attempt: int) -> http.client.HTTPResponse | None:
        """The event stream of a build, or None if the build does not exist."""
        name = str(build) if attempt == 0 else f"{build}.{attempt}"
        team, pipeline, job, name = (urllib.parse.quote(p, safe="") for p in (self.team, pipeline, job, name))
        path = f"/api/v1/teams/{team}/pipelines/{pipeline}/jobs/{job}/builds/{name}"
        res = self._get(path)
        if res is None:
            return None
        with res:
            build_id = int(_field(json.load(res), "id", int, f"concourse {self.url}: build {name}"))
        return self._get(f"/api/v1/builds/{build_id}/events", accept="text/event-stream")

    def _get(self, path: str, accept: str = "application/json") -> http.client.HTTPResponse | None:
        """GET a path with the token. None for 404."""
        req = urllib.request.Request(self.url + path, headers={"Accept": accept})
        req.add_unredirected_header("Authorization", "Bearer " + self._login())
        try:
            res = urllib.request.urlopen(req, timeout=self.timeout)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            body = e.read(300).decode(errors="replace").strip()
            raise Error(f"concourse {self.url}: GET {path}: {e.code} {e.reason}: {body or 'no message'}") from e
        except (urllib.error.URLError, OSError) as e:
            raise Error(f"concourse {self.url}: GET {path}: {e}") from e
        assert isinstance(res, http.client.HTTPResponse)
        return res

    def _login(self) -> str:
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
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as res:
                answer = json.load(res)
        except urllib.error.HTTPError as e:
            body = e.read(300).decode(errors="replace").strip()
            raise Error(
                f"concourse {self.url}: login as {self.username}: {e.code} {e.reason}: {body or 'no message'}"
            ) from e
        except (urllib.error.URLError, OSError) as e:
            raise Error(f"concourse {self.url}: login as {self.username}: {e}") from e
        # The API refuses the ID token (Concourse 7.11).
        self._token = str(_field(answer, "access_token", str, f"concourse {self.url}: login as {self.username}"))
        return self._token


def _log_payloads(stream: Any) -> Generator[str, None, None]:
    """The payloads of the log events of a server-sent event stream, up to the end event. A payload is a
    part of the log: it can have many lines, or a part of one line."""
    event = ""
    try:
        for raw in stream:
            line = raw.decode(errors="replace").rstrip("\r\n")
            if line.startswith("event:"):
                event = line[6:].strip()
                if event == "end":
                    return
            elif line.startswith("data:") and event == "event":
                data = json.loads(line[5:])
                if isinstance(data, dict) and data.get("event") == "log":
                    yield str((data.get("data") or {}).get("payload") or "")
    except (OSError, http.client.HTTPException) as e:
        raise Error(f"concourse: the log stream broke: {e}") from e


def _log_lines(stream: Any) -> Generator[str, None, None]:
    """The log lines of an event stream, without the line end. It closes the stream at the end, or when
    the caller stops the loop."""
    with stream:
        rest = ""
        for payload in _log_payloads(stream):
            *done, rest = (rest + payload).split("\n")
            yield from done
        if rest:
            yield rest


__all__ = ["Concourse"]


def _field(answer: Any, key: str, kind: type, what: str) -> Any:
    """The field `key` of a JSON answer. Raises JSONError if it is missing or of another type."""
    value = answer.get(key) if isinstance(answer, dict) else None
    if not isinstance(value, kind):
        raise JSONError(f"{what}: the answer has no {key}")
    return value
