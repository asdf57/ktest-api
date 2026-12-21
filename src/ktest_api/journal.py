"""The systemd journal of a node (node.journal): its entries, its boots and the kernel problems."""

from __future__ import annotations

import builtins
import datetime
import math
import re
from dataclasses import dataclass, field
from typing import Any, TypeAlias, TYPE_CHECKING

from . import _values
from .errors import CommandFailed, InvalidValue, JSONError
from ._json import loads_dict
from .limits import at_most
from ._util import raw_data, utc_seconds

if TYPE_CHECKING:
    from .node import Node


@dataclass(frozen=True)
class JournalBoot:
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
        The boots, in the order of the output. A line that does not have 10 columns is left out.

    Raises:
        JSONError: a line of 10 columns has an index that is not a number, or a time of a wrong form."""
    boots = []
    for line in text.splitlines():
        f = line.split()
        if len(f) == 10 and f[0] != "IDX":
            first, last = " ".join(f[2:6]), " ".join(f[6:10])
            fmt = "%a %Y-%m-%d %H:%M:%S UTC"
            if not f[0].lstrip("-").isdigit():
                raise JSONError(f"journalctl --list-boots: not an index: {line!r}")
            boots.append(
                JournalBoot(
                    int(f[0]),
                    f[1],
                    utc_seconds(first, fmt),
                    utc_seconds(last, fmt),
                    raw_data(raw, {"index": f[0], "boot_id": f[1], "first": first, "last": last}),
                )
            )
    return boots


@dataclass
class JournalEntry:
    t: float  # the seconds since the boot
    unit: str
    message: str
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
    grep: str | None = None,
    since: "JournalTime | None" = None,
    until: "JournalTime | None" = None,
    priority: str | None = None,
    identifiers: list[str] | None = None,
    fields: dict[str, str] | None = None,
    boot_wall: float | None = None,
    raw: bool = False,
    limit: int | None = None,
) -> list[str]:
    """Make the journalctl command for node.journal.entries(). Seconds since the boot need boot_wall.

    Returns:
        The command, as exact arguments.

    Raises:
        InvalidValue: a unit, a priority or a time string has a wrong form."""
    cmd: list[str] = ["journalctl", "-o", "json", "--no-pager"]
    if not raw:
        cmd.append("--output-fields=MESSAGE,_SYSTEMD_UNIT,SYSLOG_IDENTIFIER")
    if boot is not None:
        cmd += ["-b", str(boot)]
    if kernel:
        cmd.append("-k")
    for u in units or []:
        cmd += ["-u", _values.unit_name(u)]
    for i in identifiers or []:
        cmd += ["-t", i]
    if priority:
        cmd += ["-p", _values.priority(priority)]
    if grep:
        cmd += ["--case-sensitive=true", "-g", grep]
    if limit is not None:
        cmd += ["-n", str(limit)]
    for flag, value, margin in (("--since", since, -CLOCK_MARGIN), ("--until", until, CLOCK_MARGIN)):
        if isinstance(value, str):
            cmd.append(f"{flag}={_values.journal_time(value)}")
        elif isinstance(value, datetime.datetime):
            # Unix seconds: the time zone of the node has no effect. Python cuts at the exact time.
            cmd.append(f"{flag}=@{math.floor(value.timestamp()) if margin < 0 else math.ceil(value.timestamp())}")
        elif value is not None:
            assert boot_wall is not None
            cmd.append(f"{flag}=@{max(0, int(boot_wall + value + margin))}")
    for k, v in (fields or {}).items():
        cmd.append(f"{k}={v}")
    return cmd


@dataclass
class Journal:
    """The matching journal entries of one boot.

    truncated is True if the source had more matches than `entries` holds. Two cuts set it:
    - limit (-n, or Limits.max_entries) cut the matches on the node: journalctl had older matches.
    - keep dropped matches: `matched` is more than len(entries).
    `matched` and `groups` count only the matches that came from the node."""

    matched: int = 0
    entries: list[JournalEntry] = field(default_factory=list)
    groups: dict[str, int] = field(default_factory=dict)
    truncated: bool = False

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
# disk errors and a full conntrack table. A regular expression for entries(kernel=True, grep=...).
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
        grep: str | None = None,
        group: str | None = None,
        boot: int | None = 0,
        kernel: bool = False,
        since: "JournalTime | None" = None,
        until: "JournalTime | None" = None,
        priority: str | None = None,
        identifiers: list[str] | None = None,
        fields: dict[str, str] | None = None,
        keep: int | None = None,
        sudo: bool = True,
        raw: bool = False,
        limit: int | None = None,
    ) -> Journal:
        """The journal entries of a boot (0: the current boot, -1: the previous boot, None: all boots). The
        times are in seconds since that boot. journalctl runs under sudo. With sudo=False, it runs as the
        SSH user: that user sees the whole journal only in the group systemd-journal or adm.

        journalctl applies the filters on the node, so only the matching entries come back:
        - units (-u), kernel (-k), identifiers (-t).
        - priority (-p), for example "err" or "0..3".
        - fields: {"_PID": "1234"} gives the match FIELD=value.
        - grep (-g). Python checks the regexp again. A journalctl without pattern support returns all
          entries, and Python applies the filter.
        since/until is one of these:
        - The seconds since that boot. The cut is exact. It needs a boot.
        - A datetime. The cut is exact. A datetime without a time zone is the local time of this machine.
        - A journalctl time string ("-5m", "2026-12-08 10:00:00"). It is the local time of the node,
          unless it ends in UTC.
        Two values limit the entries:
        - limit: the entries that journalctl sends. journalctl sends only the newest `limit` entries
          that match. Use it to limit the data that comes over SSH. ktest-api asks for one entry more
          (-n limit+1): if it comes, the journal has more, and ktest-api drops that oldest entry.
        - keep: the entries that the result holds. `entries` holds the first `keep` (None: each entry).
          `matched` and `groups` count each match that came, also a match that keep drops.
        Limits.max_entries of the node is the ceiling of limit: the limit is the smaller of limit and
        Limits.max_entries (Limits.max_entries if limit is None).
        Journal.truncated is True if limit or keep cut the result.
        `group` counts the matches by the first capture group. raw=True: journalctl sends all fields (more
        data), and .raw of each entry holds the JSON entry. Else .raw is None.

        Returns:
            The Journal. It is empty if nothing matches or the boot is not in the journal. journalctl
            then exits with an error, but its stderr has only the notes of JOURNAL_NOTES (a text match).

        Raises:
            InvalidValue: since/until is in seconds and boot is None; grep or group is not a valid regexp;
                a unit name, a priority or a time string has a wrong form; or limit is less than 1. Nothing
                runs then.
            CommandFailed: journalctl fails, and its stderr has a line that is not in JOURNAL_NOTES.
            JSONError: the output of journalctl has a wrong form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time."""
        try:
            pattern = re.compile(grep) if grep else None
            grouping = re.compile(group) if group else None
        except re.error as e:
            raise InvalidValue(f"{self._node.name}: not a valid regexp: {e}") from e
        if limit is not None and limit < 1:
            raise InvalidValue(f"limit {limit}: give 1 or more")
        limit = at_most(limit, self._node.limits.max_entries)
        for unit in units or []:
            _values.unit_name(unit)
        if priority:
            _values.priority(priority)
        for value in (since, until):
            if isinstance(value, str):
                _values.journal_time(value)
        base = None
        if isinstance(since, (int, float)) or isinstance(until, (int, float)):
            if boot is None:
                raise InvalidValue("since/until in seconds since boot need a boot (boot=None is all boots)")
            base = self._boot_wall(boot, sudo)
            if base is None:
                return Journal()
        cmd = journalctl_args(
            boot=boot,
            units=units,
            kernel=kernel,
            grep=grep,
            since=since,
            until=until,
            priority=priority,
            identifiers=identifiers,
            fields=fields,
            boot_wall=base,
            raw=raw,
            limit=None if limit is None else limit + 1,
        )
        res = self._node.run(cmd, timeout=300, check=False, sudo=sudo)
        if grep and res.rc != 0 and "pattern" in res.stderr.lower():  # a journalctl without PCRE2
            # The same command without -g: Python applies the pattern.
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
                limit=None if limit is None else limit + 1,
            )
            res = self._node.run(cmd, timeout=300, check=False, sudo=sudo)
        # journalctl --grep exits 1 if nothing matches. A boot that is not in the journal is also not a
        # failure. The answer is then an empty Journal. Only other stderr lines are a failure.
        if res.rc != 0 and _journal_errors(res.stderr):
            raise CommandFailed(self._node.name, " ".join(cmd), res)
        lo = since if isinstance(since, (int, float)) else None
        hi = until if isinstance(until, (int, float)) else None
        wall_lo = since.timestamp() if isinstance(since, datetime.datetime) else None
        wall_hi = until.timestamp() if isinstance(until, datetime.datetime) else None
        lines = res.stdout.splitlines()
        cut = limit is not None and len(lines) > limit
        if limit is not None and cut:
            lines = lines[len(lines) - limit :]  # journalctl sends the oldest first: drop the extra oldest entry
        out = Journal()
        for line in lines:
            e = loads_dict(line, f"{self._node.name}: journalctl -o json")
            msg = e.get("MESSAGE", "")
            if isinstance(msg, list):
                msg = bytes(msg).decode(errors="replace")
            t, wall = _times(e, self._node.name)
            if (lo is not None and t < lo) or (hi is not None and t > hi):
                continue
            if (wall_lo is not None and wall < wall_lo) or (wall_hi is not None and wall > wall_hi):
                continue
            if pattern and not pattern.search(msg):
                continue
            out.matched += 1
            if grouping:
                m = grouping.search(msg)
                if m:
                    key = m.group(0)
                    if m.groups():
                        key = m.group(1)
                    out.groups[key] = out.groups.get(key, 0) + 1
            if keep is None or len(out.entries) < keep:
                out.entries.append(
                    JournalEntry(
                        t=round(t, 3),
                        unit=e.get("_SYSTEMD_UNIT", ""),
                        message=msg,
                        wall=wall,
                        identifier=e.get("SYSLOG_IDENTIFIER", ""),
                        raw=raw_data(raw, e),
                    )
                )
        out.truncated = cut or out.matched > len(out.entries)
        return out

    def boots(self, sudo: bool = True, raw: bool = False) -> "builtins.list[JournalBoot]":
        """The boots in the journal of the node, oldest first, as `journalctl --list-boots`. The index 0 is
        the current boot. journalctl runs under sudo. With sudo=False, it runs as the SSH user.
        raw=True: .raw holds what the source sent. Else .raw is None.

        Returns:
            The boots. The list is empty if the journal has none.

        Raises:
            CommandFailed: journalctl exits with a code other than 0.
            JSONError: the output of journalctl has a wrong form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time."""
        cmd = ["env", "TZ=UTC", "journalctl", "--list-boots", "--no-pager"]
        return parse_journal_boots(self._node.run(cmd, sudo=sudo).stdout, raw)

    def kernel_problems(
        self, boot: int | None = 0, keep: int | None = None, sudo: bool = True, raw: bool = False
    ) -> "Journal":
        """The kernel messages that match KERNEL_PROBLEMS. It is a short form of
        entries(kernel=True, grep=KERNEL_PROBLEMS, boot=boot, keep=keep). keep and Limits.max_entries
        apply as in entries(). Journal.truncated and raw are as in entries(). Use entries() for other messages or
        for a time range around a problem. journalctl runs under sudo, as in entries().

        Returns:
            The Journal. It is empty if nothing matches or the boot is not in the journal.

        Raises:
            CommandFailed: journalctl fails, and its stderr has a line that is not in JOURNAL_NOTES.
            JSONError: the output of journalctl has a wrong form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time."""
        return self.entries(grep=KERNEL_PROBLEMS, boot=boot, kernel=True, keep=keep, sudo=sudo, raw=raw)

    def _boot_wall(self, boot: int, sudo: bool) -> float | None:
        """Returns the wall time (Unix seconds) at the start of a boot, from one of its journal entries, or
        None if the boot has no entries. Raises CommandFailed if journalctl fails with a stderr line
        that is not in JOURNAL_NOTES, JSONError if the entry is not JSON or has no timestamps, and
        Unreachable or WaitTimeout from SSH."""
        res = self._node.run(
            ["journalctl", "-b", str(boot), "-n", "1", "-o", "json", "--output-fields=_BOOT_ID"],
            timeout=60,
            check=False,
            sudo=sudo,
        )
        if res.rc != 0 and _journal_errors(res.stderr):
            raise CommandFailed(self._node.name, f"journalctl -b {boot} -n 1", res)
        lines = res.stdout.splitlines()
        if not lines:
            return None
        e = loads_dict(lines[-1], f"{self._node.name}: journalctl -b {boot} -n 1")
        if e.get("__REALTIME_TIMESTAMP") is None or e.get("__MONOTONIC_TIMESTAMP") is None:
            raise JSONError(f"{self._node.name}: journalctl -b {boot} gives an entry with no timestamps")
        mono, wall = _times(e, self._node.name)
        return wall - mono


def _times(entry: dict[str, Any], node: str) -> tuple[float, float]:
    """Returns the monotonic time and the wall time of a journal entry, in seconds. A missing time is 0.
    Raises JSONError if one is not a number."""
    try:
        return int(entry.get("__MONOTONIC_TIMESTAMP", 0)) / 1e6, int(entry.get("__REALTIME_TIMESTAMP", 0)) / 1e6
    except (TypeError, ValueError) as e:
        raise JSONError(f"{node}: a journal entry with a time of a wrong form: {e}") from e


# The stderr notes of journalctl that come with "nothing matches" or "no such boot". They are no failure.
JOURNAL_NOTES = ("-- No entries --", "No such boot", "no persistent journal", "boot offset has no effect")


def _journal_errors(stderr: str) -> list[str]:
    """Returns the stderr lines of journalctl that are not empty and have no text of JOURNAL_NOTES.
    Raises nothing."""
    return [line for line in stderr.splitlines() if line.strip() and not any(n in line for n in JOURNAL_NOTES)]
