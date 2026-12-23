"""The systemd journal of a node (node.journal): its entries, its boots and the kernel problems."""

from __future__ import annotations

import builtins
import datetime
import math
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, TypeAlias

from . import _values
from ._json import loads_dict
from ._stderr import JOURNAL_NOTES, NO_JOURNAL_BOOT, NO_JOURNAL_PATTERN, only, says
from ._util import raw_data, utc_seconds
from .errors import CommandFailed, InvalidValue, JSONError

if TYPE_CHECKING:
    from .node import Node


@dataclass(frozen=True)
class JournalBoot:
    """A boot in the journal of a node: one line of journalctl --list-boots."""

    index: int  # the value for entries(boot=...): 0 is the current boot, -1 the boot before, ...
    boot_id: str
    first_entry: float  # the Unix time in seconds of the first journal entry of the boot
    last_entry: float  # the Unix time in seconds of the last journal entry of the boot
    raw: dict[str, str] | None = field(
        default=None, compare=False, repr=False
    )  # the columns of the line of --list-boots


def parse_journal_boots(text: str, raw: bool = False) -> "list[JournalBoot]":
    """Read the boots in the output of `TZ=UTC journalctl --list-boots`, for example
    `-1 60b6b271... Sun 2026-12-13 21:54:54 UTC Sun 2026-12-13 23:33:10 UTC`. A newer journalctl
    prints a header line first.
    raw=True: .raw holds what the source sent. Else .raw is None.

    Returns:
        The boots, in the order of the output. The parser skips the header line and an empty line. No lines
        give [].

    Raises:
        JSONError: a line does not have 10 columns, or has an index that is not a number, or a time of a
            wrong form.
        TypeError: raw is not a bool. Nothing runs."""
    _values.boolean(raw, "raw")
    boots = []
    for line in text.splitlines():
        f = line.split()
        if not f or f[0] == "IDX":
            continue
        if len(f) != 10:
            raise JSONError(f"journalctl --list-boots: a line of a wrong form: {line!r}")
        first, last = " ".join(f[2:6]), " ".join(f[6:10])
        fmt = "%a %Y-%m-%d %H:%M:%S UTC"
        try:
            idx = int(f[0]) if f[0].isascii() else None
        except ValueError:
            idx = None
        if idx is None:
            raise JSONError(f"journalctl --list-boots: not an index: {line!r}")
        boots.append(
            JournalBoot(
                idx,
                f[1],
                utc_seconds(first, fmt),
                utc_seconds(last, fmt),
                raw_data(raw, {"index": f[0], "boot_id": f[1], "first": first, "last": last}),
            )
        )
    return boots


@dataclass(frozen=True)
class JournalEntry:
    """One entry of the journal. A field with more than one value gives its first value; MESSAGE gives all
    of its values, one on each line. A binary field is decoded as UTF-8."""

    t: float  # the seconds since the boot
    unit: str  # _SYSTEMD_UNIT; "" if the entry has none
    message: str  # MESSAGE; "" if the entry has none
    wall: float = 0.0  # the Unix time in seconds
    identifier: str = ""  # SYSLOG_IDENTIFIER
    raw: dict[str, Any] | None = field(
        default=None, compare=False, repr=False
    )  # the JSON entry with all fields: only with entries(raw=True)


# The wall-clock margin in seconds for since/until in seconds since the boot. NTP can change the
# clock after the boot. Thus journalctl gets a wider window, and Python cuts on the monotonic time.
CLOCK_MARGIN = 120.0


# A time for node.journal.entries(since=, until=): the seconds since the boot, an exact datetime, or a
# journalctl time string.
JournalTime: TypeAlias = float | datetime.datetime | str


def journalctl_args(
    boot: int | None = 0,
    units: list[str] | None = None,
    kernel: bool = False,
    match: str | None = None,
    since: "JournalTime | None" = None,
    until: "JournalTime | None" = None,
    priority: str | None = None,
    identifiers: list[str] | None = None,
    fields: dict[str, str] | None = None,
    boot_wall: float | None = None,
    raw: bool = False,
    tail: int | None = None,
) -> list[str]:
    """Make the journalctl command for node.journal.entries(). Seconds since the boot need boot_wall.

    Returns:
        The command, as exact arguments.

    Raises:
        InvalidValue: a unit, a priority, a time string or a field name has a wrong form, or since/until is
            in seconds and boot_wall is None.
        TypeError: kernel or raw is not a bool, boot is not an int or None, or since or until is not a str, a
            number, a datetime or None."""
    _values.boolean(kernel, "kernel")
    if boot is not None:
        _values.integer(boot, "boot")
    _values.boolean(raw, "raw")
    cmd: list[str] = ["journalctl", "-o", "json", "--no-pager"]
    if not raw:
        cmd.append("--output-fields=MESSAGE,_SYSTEMD_UNIT,SYSLOG_IDENTIFIER")
    if boot is not None:
        cmd.append(f"--boot={boot}")
    if kernel:
        cmd.append("-k")
    for u in units or []:
        cmd += ["-u", _values.unit_name(u)]
    for i in identifiers or []:
        cmd += ["-t", i]
    if priority:
        cmd += ["-p", _values.priority(priority)]
    if match:
        cmd += ["--case-sensitive=true", "-g", match]
    if tail is not None:
        cmd += ["-n", str(tail)]
    for flag, value, margin in (("--since", since, -CLOCK_MARGIN), ("--until", until, CLOCK_MARGIN)):
        check_time(value, flag.removeprefix("--"))
        if value is None:
            continue
        if isinstance(value, str):
            cmd.append(f"{flag}={value}")
        elif isinstance(value, datetime.datetime):
            # Unix seconds: the time zone of the node has no effect. Python cuts at the exact time.
            cmd.append(f"{flag}=@{math.floor(value.timestamp()) if margin < 0 else math.ceil(value.timestamp())}")
        elif boot_wall is None:
            raise InvalidValue(f"{flag} in seconds since the boot needs boot_wall")
        else:
            cmd.append(f"{flag}=@{max(0, int(boot_wall + value + margin))}")
    for k, v in (fields or {}).items():
        cmd.append(f"{_values.journal_field(k)}={v}")
    return cmd


def check_time(value: object, what: str) -> None:
    """Check a since or an until value of node.journal.entries(): a journalctl time string, the seconds since
    the boot, a datetime or None. `what` names the value in the message. Returns nothing.

    Raises:
        InvalidValue: a time string has a wrong form, or a number is NaN or infinity.
        TypeError: the value is not a str, a number, a datetime or None (a bool is not a number here)."""
    if isinstance(value, str):
        _values.journal_time(value)
    elif isinstance(value, bool):
        raise TypeError(f"{what} must be a str, a number or a datetime, not bool")
    elif isinstance(value, (int, float)):
        if not math.isfinite(value):
            raise InvalidValue(f"{what} is {value}: give a finite number")
    elif value is not None and not isinstance(value, datetime.datetime):
        raise TypeError(f"{what} must be a str, a number or a datetime, not {type(value).__name__}")


@dataclass(frozen=True)
class Journal:
    """The matching journal entries of one boot.

    `entries` holds each match that came from the node; len(entries) is the count. `groups` counts them
    by the first capture group. A Journal has no truncated: tail selects the newest entries, so older
    entries are expected."""

    entries: list[JournalEntry] = field(default_factory=list)
    groups: dict[str, int] = field(default_factory=dict)

    @property
    def first(self) -> float | None:
        """The time of the first entry, in seconds since the boot.

        Returns:
            The time, or None if there is no entry.

        Raises:
            Nothing."""
        if not self.entries:
            return None
        return self.entries[0].t


# Kernel messages that tell of a common problem: hung tasks, OOM kills, kernel bugs, lockups, segfaults,
# disk errors and a full conntrack table. A regular expression for entries(kernel=True, match=...).
KERNEL_PROBLEMS = (
    r"blocked for more than|hung_task|Out of memory|oom-kill|Killed process|Oops|BUG:|soft lockup"
    r"|hard LOCKUP|Call Trace|segfault|I/O error|EXT4-fs error|XFS.*error|nf_conntrack: table full"
    r"|NETDEV WATCHDOG"
)


class NodeJournal:
    """The systemd journal of a node (node.journal), read with journalctl over SSH."""

    def __init__(self, node: Node) -> None:
        """The journal of node. Nothing runs. Raises nothing."""
        self._node = node

    def entries(
        self,
        units: list[str] | None = None,
        match: str | None = None,
        group: str | None = None,
        boot: int | None = 0,
        kernel: bool = False,
        since: "JournalTime | None" = None,
        until: "JournalTime | None" = None,
        priority: str | None = None,
        identifiers: list[str] | None = None,
        fields: dict[str, str] | None = None,
        sudo: bool = True,
        raw: bool = False,
        tail: int | None = None,
    ) -> Journal | None:
        """The journal entries of a boot (0: the current boot, -1: the previous boot, None: all boots). The
        times are in seconds since that boot. journalctl runs under sudo. With sudo=False, it runs as the
        SSH user: that user sees the whole journal only in the group systemd-journal or adm.

        journalctl applies the filters on the node, so only the matching entries come back:
        - units (-u), kernel (-k), identifiers (-t).
        - priority (-p), for example "err" or "0..3".
        - fields: {"_PID": "1234"} gives the match FIELD=value.
        - match (-g). Python checks the regexp again. If journalctl has no pattern support (it fails with
          "pattern" in its stderr), ktest-api runs it again without -g. Python then applies the filter.
        since/until is one of these:
        - The seconds since that boot. The cut is exact. It needs a boot.
        - A datetime. The cut is exact. A datetime without a time zone is the local time of this machine.
        - A journalctl time string ("-5m", "2026-12-08 10:00:00"). It is the local time of the node,
          unless it ends in UTC.
        tail limits the entries: journalctl sends only the newest `tail` entries that match (-n tail).
        Use it to limit the data that comes over SSH. Without tail, journalctl sends each match.
        tail does not limit the time of a search: if no entry matches, journalctl -g reads the whole boot.
        On a node with a big journal, this can take a minute. Give since= on a busy node.
        `group` counts the matches by the first capture group. raw=True: journalctl sends all fields (more
        data), and .raw of each entry holds the JSON entry. Else .raw is None.

        Returns:
            The Journal. It is empty if the boot is in the journal and nothing matches. With match,
            journalctl exits 1 with no output and no stderr if nothing matches. Else each line of its
            stderr has a note of JOURNAL_NOTES (a text match, case ignored).
            None if the boot is not in the journal: journalctl fails, each line of its stderr has a note of
            JOURNAL_NOTES, and one line has a note of NO_JOURNAL_BOOT (a text match, case ignored). With
            since/until in seconds, None also if the boot has no entry. boot=None never gives None.

        Raises:
            InvalidValue: since/until is in seconds and boot is None; match or group is "" or not a valid
                regexp; a unit name, a priority, a time string or a field name has a wrong form; or tail is less
                than 1. Nothing runs.
            TypeError: kernel, sudo or raw is not a bool; boot is not an int or None; units or identifiers
                is not a list of str; fields is not a dict of str; match, group or priority is not a str; tail
                is not an int; or since or until is not a str, a number, a datetime or None. Nothing runs.
            CommandFailed: journalctl fails, and its stderr is empty (except exit 1 with no output for a
                match) or has a line with no note of JOURNAL_NOTES. Also the exit code 127 (no journalctl).
            JSONError: the output of journalctl has a wrong form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time."""
        _values.boolean(kernel, "kernel")
        _values.boolean(sudo, "sudo")
        _values.boolean(raw, "raw")
        match, group = _values.optional_filter(match, "match"), _values.optional_filter(group, "group")
        if match is not None:
            _values.plain_text(match, "match")
        try:
            pattern = re.compile(match) if match else None
            grouping = re.compile(group) if group else None
        except re.error as e:
            raise InvalidValue(f"{self._node.name}: not a valid regexp: {e}") from e
        _values.optional_count(tail, "tail")
        if boot is not None:
            _values.integer(boot, "boot")  # a bool or a str would go out as --boot=True
        if units is not None:
            units = [_values.unit_name(u) for u in _values.texts(units, "units")]
        if identifiers is not None:
            identifiers = [_values.plain_text(i, "an identifier") for i in _values.texts(identifiers, "identifiers")]
        if fields is not None:
            fields = {
                _values.journal_field(k): _values.plain_text(v, f"field {k}")
                for k, v in _values.text_map(fields, "fields").items()
            }
        if priority is not None:
            _values.priority(priority)
        check_time(since, "since")
        check_time(until, "until")
        base = None
        if isinstance(since, (int, float)) or isinstance(until, (int, float)):
            if boot is None:
                raise InvalidValue("since/until in seconds since boot need a boot (boot=None is all boots)")
            base = self._boot_wall(boot, sudo)
            if base is None:
                return None
        # When until is widened for clock margin or sub-second rounding, cutting with -n on the node could
        # return only post-until entries that Python then drops. Apply tail in Python in that case.
        python_tail = tail is not None and isinstance(until, (int, float, datetime.datetime))
        cmd = journalctl_args(
            boot=boot,
            units=units,
            kernel=kernel,
            match=match,
            since=since,
            until=until,
            priority=priority,
            identifiers=identifiers,
            fields=fields,
            boot_wall=base,
            raw=raw,
            tail=None if python_tail else tail,
        )
        used_grep = match is not None
        res = self._node.run(cmd, timeout=300, check=False, sudo=sudo)
        if match and says(res.rc, res.stderr, NO_JOURNAL_PATTERN):  # a journalctl without PCRE2
            # The same command without -g: Python applies the pattern and tail.
            used_grep = False
            python_tail = tail is not None
            cmd = journalctl_args(
                boot=boot,
                units=units,
                kernel=kernel,
                since=since,
                until=until,
                priority=priority,
                identifiers=identifiers,
                fields=fields,
                boot_wall=base,
                raw=raw,
                tail=None,
            )
            res = self._node.run(cmd, timeout=300, check=False, sudo=sudo)
        # journalctl --grep exits 1 with no output and no stderr if nothing matches (systemd 257): an empty
        # Journal. journalctl also fails with only the notes of JOURNAL_NOTES if nothing matches (an empty
        # Journal) or if the boot is not in the journal (None).
        no_match = used_grep and res.rc == 1 and not res.stdout.strip() and not res.stderr.strip()
        if res.rc != 0 and not no_match and not only(res.rc, res.stderr, JOURNAL_NOTES):
            raise CommandFailed(self._node.name, " ".join(cmd), res)
        if boot is not None and says(res.rc, res.stderr, NO_JOURNAL_BOOT):
            return None
        lo = since if isinstance(since, (int, float)) else None
        hi = until if isinstance(until, (int, float)) else None
        wall_lo = since.timestamp() if isinstance(since, datetime.datetime) else None
        wall_hi = until.timestamp() if isinstance(until, datetime.datetime) else None
        lines = res.stdout.splitlines()
        matched: builtins.list[JournalEntry] = []
        for line in lines:
            e = loads_dict(line, f"{self._node.name}: journalctl -o json")
            msg = "\n".join(field_values(e.get("MESSAGE")))
            t, wall = _times(e, self._node.name)
            if (lo is not None and t < lo) or (hi is not None and t > hi):
                continue
            if (wall_lo is not None and wall < wall_lo) or (wall_hi is not None and wall > wall_hi):
                continue
            if pattern and not pattern.search(msg):
                continue
            matched.append(
                JournalEntry(
                    t=round(t, 3),
                    unit=next(iter(field_values(e.get("_SYSTEMD_UNIT"))), ""),
                    message=msg,
                    wall=wall,
                    identifier=next(iter(field_values(e.get("SYSLOG_IDENTIFIER"))), ""),
                    raw=raw_data(raw, e),
                )
            )
        if python_tail and tail is not None:
            matched = matched[-tail:]
        out = Journal(entries=matched)
        if grouping:
            for entry in matched:
                m = grouping.search(entry.message)
                if m:
                    key = m.group(1) if m.groups() and m.group(1) is not None else m.group(0)
                    out.groups[key] = out.groups.get(key, 0) + 1
        return out

    def boots(self, sudo: bool = True, raw: bool = False) -> "builtins.list[JournalBoot]":
        """The boots in the journal of the node, oldest first. The index 0 is the current boot. It runs the
        exact command `env TZ=UTC journalctl --list-boots --no-pager` under sudo. With sudo=False,
        journalctl runs as the SSH user.
        raw=True: .raw holds what the source sent. Else .raw is None.

        Returns:
            The boots. The list is empty if the journal has none: journalctl exits with an error, and each
            line of its stderr has a note of JOURNAL_NOTES (a text match, case ignored), as in entries().

        Raises:
            CommandFailed: journalctl fails, and its stderr is empty or has a line with no note of
                JOURNAL_NOTES.
            JSONError: the output of journalctl has a wrong form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time.
            TypeError: sudo or raw is not a bool. Nothing runs."""
        _values.boolean(sudo, "sudo")
        _values.boolean(raw, "raw")
        cmd = ["env", "TZ=UTC", "journalctl", "--list-boots", "--no-pager"]
        res = self._node.run(cmd, sudo=sudo, check=False)
        if res.rc != 0 and only(res.rc, res.stderr, JOURNAL_NOTES):
            return []
        if res.rc != 0:
            raise CommandFailed(self._node.name, " ".join(cmd), res)
        return parse_journal_boots(res.stdout, raw)

    def kernel_problems(
        self,
        boot: int | None = 0,
        sudo: bool = True,
        raw: bool = False,
        tail: int | None = None,
    ) -> "Journal | None":
        """The kernel messages that match KERNEL_PROBLEMS. It is a short form of
        entries(kernel=True, match=KERNEL_PROBLEMS, boot=boot, tail=tail). tail applies as in
        entries(): tail gives the newest `tail` matches (journalctl -n). raw is as in
        entries(). Use entries() for other messages or for a time range around a
        problem. journalctl runs under sudo, as in entries().

        Returns:
            The Journal. It is empty if the boot is in the journal and nothing matches. None if the boot
            is not in the journal, as in entries().

        Raises:
            InvalidValue: tail is less than 1. Nothing runs.
            CommandFailed: journalctl fails, and its stderr is empty or has a line with no note of
                JOURNAL_NOTES.
            JSONError: the output of journalctl has a wrong form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time.
            TypeError: sudo or raw is not a bool, boot is not an int or None, or tail is not an int. Nothing runs."""
        _values.boolean(sudo, "sudo")
        _values.boolean(raw, "raw")
        return self.entries(match=KERNEL_PROBLEMS, boot=boot, kernel=True, sudo=sudo, raw=raw, tail=tail)

    def _boot_wall(self, boot: int, sudo: bool) -> float | None:
        """Returns the wall time (Unix seconds) at the start of a boot, from one of its journal entries, or
        None if the boot has no entries (also if the boot is not in the journal). Raises CommandFailed if
        journalctl fails with a stderr line that is not in JOURNAL_NOTES, JSONError if the entry is not JSON
        or has no timestamps, and Unreachable or WaitTimeout from SSH. A failure with an empty stderr raises
        CommandFailed."""
        res = self._node.run(
            ["journalctl", f"--boot={boot}", "-n", "1", "-o", "json", "--output-fields=_BOOT_ID"],
            timeout=60,
            check=False,
            sudo=sudo,
        )
        if res.rc != 0 and not only(res.rc, res.stderr, JOURNAL_NOTES):
            raise CommandFailed(self._node.name, f"journalctl --boot={boot} -n 1", res)
        lines = res.stdout.splitlines()
        if not lines:
            return None
        e = loads_dict(lines[-1], f"{self._node.name}: journalctl --boot={boot} -n 1")
        mono, wall = _times(e, self._node.name)
        return wall - mono


def field_values(value: object) -> list[str]:
    """Read one field of journalctl -o json. A field is a string, or an array of bytes for binary data. A
    field with more than one value is an array of these. journalctl gives null for a field that is too
    large.

    Returns:
        The values as text, in their order. Bytes are UTF-8, and a wrong byte becomes U+FFFD. The list is
        empty for null or for a value of another form.

    Raises:
        Nothing."""
    if isinstance(value, str):
        return [value]
    if not isinstance(value, list):
        return []
    if value and all(isinstance(b, int) and 0 <= b <= 255 for b in value):
        return [bytes(value).decode(errors="replace")]
    return [text for item in value for text in field_values(item) if isinstance(item, (str, list))]


def _times(entry: dict[str, Any], node: str) -> tuple[float, float]:
    """Returns the monotonic time and the wall time of a journal entry, in seconds. journalctl -o json gives
    both in each entry. Raises JSONError if one is missing or is not a number."""
    mono, wall = entry.get("__MONOTONIC_TIMESTAMP"), entry.get("__REALTIME_TIMESTAMP")
    if mono is None or wall is None:
        raise JSONError(f"{node}: a journal entry with no __MONOTONIC_TIMESTAMP or __REALTIME_TIMESTAMP")
    try:
        return int(mono) / 1e6, int(wall) / 1e6
    except (TypeError, ValueError) as e:
        raise JSONError(f"{node}: a journal entry with a time of a wrong form: {e}") from e
