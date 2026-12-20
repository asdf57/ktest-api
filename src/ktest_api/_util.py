"""Small helpers of the clients: durations, node names and paths."""

from __future__ import annotations

import datetime
import os
import re
from typing import TYPE_CHECKING, TypeAlias

from ._current import InvalidValue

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
    if isinstance(node, str):
        return node
    return node.name


def abs_path(p: str) -> str:
    """The absolute path, with ~ expanded."""
    return os.path.abspath(os.path.expanduser(p))


def utc_seconds(text: str, fmt: str) -> float:
    """The Unix time of a UTC time in the format fmt."""
    return datetime.datetime.strptime(text, fmt).replace(tzinfo=datetime.UTC).timestamp()
