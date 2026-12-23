"""The results of calls: command results, wait results, boots, handles and cut lists."""

import builtins
import datetime
import heapq
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from . import _values
from ._json import loads_dict, loads_list


@dataclass(frozen=True)
class LogLine:
    """One line of the log of a container, from k8s.log_lines() or node.cri.log_lines()."""

    time: datetime.datetime  # the time of the line (UTC), as the runtime wrote it, to the microsecond
    text: str  # the line, without its time and without the newline


# The time at the start of a line of a container log: RFC 3339 with up to nine digits of the second.
_LOG_TIME = re.compile(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d{1,9}))?(Z|[+-]\d\d:\d\d)")


def log_time(stamp: str) -> int | None:
    """Read a RFC 3339 time with up to nine digits of the second: the time of a container log line.

    Returns:
        The time in nanoseconds since 1970, or None if the text is not such a time.

    Raises:
        Nothing."""
    match = _LOG_TIME.fullmatch(stamp)
    if match is None:
        return None
    try:
        second = datetime.datetime.fromisoformat(match.group(1) + match.group(3).replace("Z", "+00:00"))
    except ValueError:
        return None
    return int(second.timestamp()) * 1_000_000_000 + int((match.group(2) or "").ljust(9, "0"))


def timed_lines(stream: str) -> list[tuple[int, str]]:
    """Read the lines of a log with times (`crictl logs --timestamps`, or the API with timestamps=true).

    Returns:
        Each line with its time in nanoseconds since 1970 and its text (with the newline). A line with no
        time gets the time of the line before it (0 for a first line).

    Raises:
        Nothing."""
    found: list[tuple[int, str]] = []
    last = 0
    for line in stream.splitlines(keepends=True):
        stamp, _, text = line.partition(" ")
        nanos = log_time(stamp)
        if nanos is None:
            text = line
        else:
            last = nanos
        found.append((last, text))
    return found


def log_lines(streams: Iterable[str], max_bytes: int | None = None) -> tuple[list[LogLine], bool]:
    """Put the lines of logs with times in the order of their times, as LogLine objects. A line with no time
    keeps its place after the line before it in its stream. The function skips a line with no time before
    the first time of its stream: it is not a line of the container (for example a warning of crictl).
    max_bytes: keep the oldest lines while the bytes of the source lines (with their times) are at most
    max_bytes. The function skips the line that goes over the limit and the lines after it.

    Returns:
        The lines, and True if max_bytes cut the source.

    Raises:
        Nothing."""
    texts = list(streams)
    merged = heapq.merge(*(_with_size(s) for s in texts), key=lambda line: line[0])
    found: list[LogLine] = []
    used = 0
    for nanos, text, size in merged:
        used += size
        if max_bytes is not None and used > max_bytes:
            return found, True
        if nanos:
            seconds, rest = divmod(nanos, 1_000_000_000)
            when = datetime.datetime.fromtimestamp(seconds, datetime.UTC) + datetime.timedelta(
                microseconds=rest // 1000
            )
            found.append(LogLine(when, text.removesuffix("\n").removesuffix("\r")))
    return found, False


def _with_size(stream: str) -> list[tuple[int, str, int]]:
    """Returns the lines of timed_lines() with the bytes of each source line. Raises nothing."""
    sizes = [len(line.encode()) for line in stream.splitlines(keepends=True)]
    return [(nanos, text, size) for (nanos, text), size in zip(timed_lines(stream), sizes, strict=True)]


def log_since(since: datetime.datetime) -> str:
    """Write a time for the source of a log (sinceTime of the API, --since of crictl). A datetime without a
    time zone is the local time of this machine.

    Returns:
        The time as RFC 3339 in UTC, to the second, rounded down.

    Raises:
        Nothing."""
    return since.astimezone(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True)
class LogText:
    """The log of a container, from k8s.logs() or node.cri.logs()."""

    text: str  # the log: at most max_bytes bytes, if the call gives max_bytes
    truncated: bool  # True if max_bytes cut the log; tail selects lines and never sets it


class Items[T](builtins.list[T]):
    """A list that tells if the source had more items than the list holds. These calls return it:
    k8s.list(), pods(), running_pods(), nodes(), workloads(), events(), k8s.log_lines(),
    node.cri.log_lines() and Concourse.builds().

    truncated is True if `limit` or `max_bytes` cut the list. For a Kubernetes list, the API then sends
    metadata.continue (or metadata.remainingItemCount above 0). Without a limit, it is False. The rule of
    ktest-api: limit and max_bytes set truncated; tail selects data and never sets it.

    Items is a list: len(), iteration, == and the index work. A slice, a copy or sorted() of it is a
    plain list without truncated."""

    def __init__(self, items: Iterable[T] = (), truncated: bool = False) -> None:
        """Keep the items and the flag. Raises TypeError if truncated is not a bool."""
        super().__init__(items)
        self._truncated = _values.boolean(truncated, "truncated")

    @property
    def truncated(self) -> bool:
        """The flag that tells if the source had more items than the list holds.

        Returns:
            True if `limit` or `max_bytes` cut the list, else False.

        Raises:
            Nothing."""
        return self._truncated


class Handle:
    """A change, with the old state in memory. undo() restores the old state now. A second undo()
    does nothing. Nothing calls undo() unless the caller calls it. If the process stops, the handle
    is lost."""

    def __init__(self, restore: Callable[[], None] | None = None) -> None:
        """Keep the function that restores the old state. None makes a Handle whose undo() does nothing.
        Raises TypeError if restore is not a function or None."""
        self._restore = restore if restore is None else _values.function(restore, "restore")

    def undo(self) -> None:
        """Restore the state from before the change. After an undo() that succeeds, a second undo() does
        nothing. If an undo() fails, the next undo() tries the whole restore again. The action that made
        the Handle tells what its undo() does:

        - k8s.apply(), k8s.create_namespace(): for each object, the newest first, apply the old object again, or
          delete an object that did not exist and wait up to 600 s until it is gone. An object that is
          gone already is not an error.
        - k8s.set_labels(), k8s.set_annotations(), k8s.patch(), k8s.scale(), k8s.cordon(), k8s.uncordon(): set the old
          values of the changed keys with a merge patch.
        - node.replace_file(): node.restore_file(path) moves the saved original back.
        - node.set_sysctl(): write the old value of the sysctl back.
        - node.load_module(), node.unload_module(): unload or load the module again, if the call changed it.
        - Device.create_vfs(): write 0 to sriov_numvfs. Device.remove_vfs(): write the old count.
        - Device.set_vf(): set the old values of the changed settings of the VF.
        - NetNS.add_vlan(): delete the interface. NetNS.add_address(), NetNS.add_route(): delete the address or
          the route. NetNS.set_link(): set the old state.
        - NetNS.move_link(): move the link back with its old name. NetNS.rename_link(): give the old name.
          NetNS.set_mtu(): set the old MTU.
        - Interface.set_feature(), Interface.set_rings(), Interface.set_channels(): set the old values with
          ethtool.
        - A Handle of an action with ignore_not_found=True that found no object: nothing.
        - A Handle of an action whose object was in the asked state already: nothing (docs/errors.md).

        Raises:
            NotFound: the object to restore is gone (KubeNotFound: the patched object, or the namespace
                of an object to apply again), the saved original of replace_file() is gone, or the device or
                the interface is gone.
            KubeError: the API does not know the kind, or refuses the call (a StatusError with .code).
            JSONError: the answer of the API is not a JSON object.
            CommandFailed: the move of restore_file() fails, or the write or the command that restores the old
                state fails.
            Unreachable: the API or SSH does not answer.
            WaitTimeout: the API or the command does not answer in time, or a deleted object is still
                there after 600 s."""
        if self._restore is not None:
            self._restore()
            self._restore = None


@dataclass(frozen=True)
class Result:
    """The result of a node command. stderr has no noise lines of ssh and sudo."""

    rc: int  # the exit code; -1 if a signal stopped the ssh client
    stdout: str
    stderr: str
    duration: float  # the seconds that the command took

    @property
    def ok(self) -> bool:
        """The success of the command.

        Returns:
            True if the exit code is 0.

        Raises:
            Nothing."""
        return self.rc == 0

    def json(self) -> dict[str, Any]:
        """Read stdout as a JSON object, for example .json().get("items", []). Use it for crictl -o json, kubectl
        -o json and similar commands.

        Returns:
            The object, as a dict.

        Raises:
            JSONError: stdout is not JSON, or not a JSON object."""
        return loads_dict(self.stdout, "stdout")

    def json_list(self) -> "builtins.list[dict[str, Any]]":
        """Read stdout as a JSON list of objects (ip -j, tc -j, nft -j).

        Returns:
            The objects. Empty output gives [].

        Raises:
            JSONError: stdout is not JSON, or not a list of objects."""
        return loads_list(self.stdout, "stdout")

    def lines(self) -> list[str]:
        """The lines of stdout that are not empty, without the leading and trailing spaces.

        Returns:
            The lines.

        Raises:
            Nothing."""
        return [line.strip() for line in self.stdout.splitlines() if line.strip()]


@dataclass(frozen=True)
class Boot:
    """A completed reboot: the boot ID changed (reboot() makes sure of it). The times are UTC
    (RFC 3339)."""

    node: str
    old_boot_id: str
    new_boot_id: str
    issued_at: str  # the time when the reboot method returned
    down_at: str | None  # the time when ktest-api saw the node go down (None: it did not see it)
    up_at: str  # the time when the node answered with the new boot ID


@dataclass(frozen=True)
class WaitResult:
    """The result of a wait."""

    ok: bool  # True if the wait reached its condition
    elapsed: float  # the seconds of the wait
    state: Any  # the last state that the wait saw, or None

    def __bool__(self) -> bool:
        """Returns ok: a WaitResult is true if the wait reached its condition. Raises nothing."""
        return self.ok
