"""Small helpers of the clients: durations, node names and paths."""

from __future__ import annotations

import datetime
import os
import re
from typing import TYPE_CHECKING, TypeAlias

from .errors import InvalidValue, JSONError

if TYPE_CHECKING:
    from .node import Node

Duration: TypeAlias = str | int | float

_DURATION = re.compile(r"(\d+(?:\.\d+)?)(ms|h|m|s)")
_UNIT_SECONDS = {"h": 3600.0, "m": 60.0, "s": 1.0, "ms": 0.001}


def seconds(value: Duration) -> float:
    """Convert a duration param to seconds. The param is "1h30m", "90s", "250ms" or a number of seconds. A
    bool is not a duration: True is not 1 second.

    Returns:
        The seconds: 0 or more.

    Raises:
        InvalidValue: the text is not a duration, or the value is negative or NaN.
        TypeError: the value is not a str, an int or a float."""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise TypeError(f"a duration must be a str, an int or a float, not {type(value).__name__}")
    found = float(value) if isinstance(value, (int, float)) else _text_seconds(value)
    if not found >= 0:
        raise InvalidValue(f"not a duration: {value!r}: give 0 or more")
    return found


def _text_seconds(value: str) -> float:
    """Returns the seconds of a duration text: a number, or parts such as "1h30m". Raises InvalidValue if the
    text is not a duration."""
    text = value.strip()
    try:
        return float(text)
    except ValueError:
        pass
    parts = _DURATION.findall(text)
    if not parts or "".join(n + u for n, u in parts) != text:
        raise InvalidValue(f"not a duration: {value!r}")
    return sum(float(n) * _UNIT_SECONDS[u] for n, u in parts)


def name_of(node: "Node | str", what: str = "the node") -> str:
    """Returns the name of a node: the str as it is, or node.name. `what` names the value in the message.
    Raises TypeError if the value is not a str and has no str attribute "name"."""
    if isinstance(node, str):
        return node
    name = getattr(node, "name", None)
    if not isinstance(name, str):
        raise TypeError(f"{what} must be a Node or a str, not {type(node).__name__}")
    return name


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


# The stderr texts of a path that does not exist. "Not a directory" (ENOTDIR): a path under a regular file,
# for example /etc/hostname/x or /sys/class/net/bonding_masters/device.
NOT_THERE = ("No such file", "Not a directory")


def path_not_there(rc: int, stderr: str) -> bool:
    """Tell if a failed command says that a path does not exist: the stderr has "No such file" or "Not a
    directory". The exit code 127 (command not found) is never "not there": the program is missing, not
    the path. Each function that reads a path of a node uses this test.

    Returns:
        True if the path does not exist, else False.

    Raises:
        Nothing."""
    return rc != 127 and any(m in stderr for m in NOT_THERE)


PROGRESS_EVERY = 60.0  # seconds between the "still waiting" lines of a wait


def progress_line(what: str, elapsed: float, timeout: float, status: object = None) -> str:
    """Returns the "still waiting" line of a long wait, with the status if it is not None. Raises nothing."""
    line = f"still waiting: {what} ({elapsed:.0f}s of {timeout:.0f}s)"
    return f"{line}: {status}" if status is not None else line


def raw_data[T](raw: bool, data: T) -> T | None:
    """The value of the .raw field of a typed class: the data that the source sent with raw=True, None
    without. Each parse function and each from_raw() uses it.

    Returns:
        data if raw is True, else None.

    Raises:
        Nothing."""
    return data if raw else None
