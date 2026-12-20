"""Small helpers of the clients: durations, node names and paths."""

from __future__ import annotations

import datetime
import os
import re
from typing import TYPE_CHECKING, TypeAlias

from .errors import Error, InvalidValue, JSONError, Unreachable, WaitTimeout
from .result import WaitResult

if TYPE_CHECKING:
    from .node import Node

Duration: TypeAlias = str | int | float

_DURATION = re.compile(r"(\d+(?:\.\d+)?)(ms|h|m|s)")
_UNIT_SECONDS = {"h": 3600.0, "m": 60.0, "s": 1.0, "ms": 0.001}


def seconds(value: Duration) -> float:
    """Convert a duration param to seconds. The param is "1h30m", "90s", "250ms" or a number of seconds.

    Returns:
        The seconds.

    Raises:
        InvalidValue: the text is not a duration."""
    if isinstance(value, (int, float)):
        return float(value)
    text = value.strip()
    try:
        return float(text)
    except ValueError:
        pass
    parts = _DURATION.findall(text)
    if not parts or "".join(n + u for n, u in parts) != text:
        raise InvalidValue(f"not a duration: {value!r}")
    return sum(float(n) * _UNIT_SECONDS[u] for n, u in parts)


def name_of(node: "Node | str") -> str:
    """Returns the name of a node: the str as it is, or node.name. Raises nothing."""
    if isinstance(node, str):
        return node
    return node.name


def setting(value: str | None, env: str) -> str | None:
    """Returns the value of a constructor keyword, else the environment variable env, else None. An empty
    value counts as no value. Raises nothing."""
    return value or os.environ.get(env) or None


def abs_path(p: str) -> str:
    """Returns the absolute local path, with ~ expanded. Raises nothing."""
    return os.path.abspath(os.path.expanduser(p))


def utc_seconds(text: str, fmt: str) -> float:
    """Returns the Unix time of a UTC time in the format fmt. Raises JSONError if the text does not have
    the format."""
    try:
        return datetime.datetime.strptime(text, fmt).replace(tzinfo=datetime.UTC).timestamp()
    except ValueError as e:
        raise JSONError(f"not a time of the form {fmt!r}: {text!r}") from e


PROGRESS_EVERY = 60.0  # seconds between the "still waiting" lines of a wait


def progress_line(what: str, elapsed: float, timeout: float, status: object = None) -> str:
    """Returns the "still waiting" line of a long wait, with the status if it is not None. Raises nothing."""
    line = f"still waiting: {what} ({elapsed:.0f}s of {timeout:.0f}s)"
    return f"{line}: {status}" if status is not None else line


def no_answer(what: str, e: OSError, timeout: float) -> Error:
    """Returns the error for an HTTP request with no HTTP answer: WaitTimeout if the time ran out,
    Unreachable for each other cause (connection, DNS, TLS). urllib puts the cause of a URLError in its
    reason. Raises nothing: the caller raises the returned error."""
    if isinstance(e, TimeoutError) or isinstance(getattr(e, "reason", None), TimeoutError):
        return WaitTimeout(f"{what}: an answer", WaitResult(False, timeout, str(e)))
    return Unreachable(f"{what}: {e}")
