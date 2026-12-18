"""The checks of the values that a method sends to a node. A method calls the check of each value
before it runs a command. A bad value raises InvalidValue, and the node gets nothing."""

import re
from typing import Literal, cast, get_args

from ._current import InvalidValue

Table = Literal["filter", "nat", "mangle", "raw", "security"]  # the tables of iptables
TABLES = tuple(str(t) for t in get_args(Table))

UNIT = re.compile(r"[A-Za-z0-9:_.\\@*?\[\]-]{1,255}")  # a systemd unit name, or a glob of names
PRIORITY = ("emerg", "alert", "crit", "err", "warning", "notice", "info", "debug", *"01234567")
JOURNAL_TIME = re.compile(r"[\w :+.@-]{1,40}")  # "-10m", "2026-12-15 10:00:00", "today", "@1765000000"
PACKAGE = re.compile(r"[a-z0-9][a-z0-9.+-]*(:[a-z0-9-]+)?")  # a dpkg name, also name:arch
PACKAGE_PATTERN = re.compile(r"[a-z0-9.+*?\[\]:-]{1,128}")  # a dpkg name with glob characters


def unit_name(name: str) -> str:
    """The name, if it is a systemd unit name or a glob of names. Raises InvalidValue if not."""
    if not UNIT.fullmatch(name) or name.startswith("-"):
        raise InvalidValue(f"{name!r} is not a systemd unit name")
    return name


def priority(value: str) -> str:
    """The value, if it is a journal priority ("err", "3") or a range ("0..3"). Raises InvalidValue if
    not."""
    if not all(part in PRIORITY for part in value.split("..", 1)):
        raise InvalidValue(
            f"{value!r} is not a journal priority: give one of {', '.join(PRIORITY[:8])}, 0 to 7, or a..b"
        )
    return value


def journal_time(value: str) -> str:
    """The value, if it has the form of a journalctl time. Raises InvalidValue if not."""
    if not JOURNAL_TIME.fullmatch(value):
        raise InvalidValue(f"{value!r} is not a journalctl time, for example -10m or 2026-12-15 10:00:00")
    return value


def package_name(name: str) -> str:
    """The name, if it is a dpkg package name (also name:arch). Raises InvalidValue if not."""
    if not PACKAGE.fullmatch(name):
        raise InvalidValue(f"{name!r} is not a dpkg package name")
    return name


def package_pattern(pattern: str) -> str:
    """The pattern, if it is a dpkg name with glob characters (*, ?, [...]). Raises InvalidValue if not."""
    if not PACKAGE_PATTERN.fullmatch(pattern) or pattern.startswith("-"):
        raise InvalidValue(f"{pattern!r} is not a dpkg package name or glob")
    return pattern


def table(name: str) -> Table:
    """The name, if it is an iptables table. Raises InvalidValue if not."""
    if name in TABLES:
        return cast(Table, name)
    raise InvalidValue(f"{name!r} is not an iptables table: give one of {', '.join(TABLES)}")
