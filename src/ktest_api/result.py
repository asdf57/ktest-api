"""The results of calls: command results, wait results, boots and handles."""

import builtins
import json
from collections.abc import Callable
from dataclasses import dataclass

from ._current import Error
from ._json import Json, JSONValue, get_dict, get_list, loads


class WaitTimeout(Error, TimeoutError):
    """A wait runs out of time. .result.state holds the last state that the wait saw."""

    def __init__(self, what: str, result: "WaitResult") -> None:
        super().__init__(
            f"{what} not reached after {result.elapsed:.0f}s; last state: {json.dumps(result.state)[:1000]}"
        )
        self.result = result


class Handle:
    """A change, with the old state in memory. undo() restores the old state now. A second undo()
    does nothing. Nothing calls undo() unless the caller calls it. If the process stops, the handle
    is lost."""

    def __init__(self, restore: Callable[[], None] | None = None) -> None:
        self._restore = restore

    def undo(self) -> None:
        """Restore the state from before the change. A second undo() does nothing.

        Raises:
            Error: the restore fails. Then a second undo() tries again. A KubeError or a CommandFailed
                tells the cause."""
        if self._restore is not None:
            self._restore()
            self._restore = None


@dataclass
class Result:
    rc: int
    stdout: str
    stderr: str
    duration: float

    @property
    def ok(self) -> bool:
        """Tells if the command succeeded.

        Returns:
            True if the exit code is 0.

        Raises:
            Nothing."""
        return self.rc == 0

    def json(self) -> Json:
        """Read stdout as a JSON object with typed reads, for example .json().objs("items"). Use it for
        crictl -o json, kubectl -o json and similar commands.

        Returns:
            The object, as a Json.

        Raises:
            ValueError: stdout is not JSON.
            JSONError: stdout is not a JSON object."""
        return Json(get_dict(loads(self.stdout)))

    def json_list(self) -> "builtins.list[Json]":
        """Read stdout as a JSON list of objects (ip -j, tc -j, nft -j).

        Returns:
            The objects. Empty output gives [].

        Raises:
            ValueError: stdout is not JSON.
            JSONError: stdout is not a list of objects."""
        return [Json(get_dict(item)) for item in get_list(loads(self.stdout or "[]"))]

    def lines(self) -> list[str]:
        """The lines of stdout that are not empty, without the leading and trailing spaces.

        Returns:
            The lines.

        Raises:
            Nothing."""
        return [line.strip() for line in self.stdout.splitlines() if line.strip()]


@dataclass
class Boot:
    """A completed reboot: the boot ID changed (reboot() makes sure of it). The times are UTC
    (RFC 3339)."""

    node: str
    old_boot_id: str
    new_boot_id: str
    issued_at: str  # the time when the reboot method returned
    down_at: str | None  # the time when ktest-api saw the node go down (None: it did not see it)
    up_at: str  # the time when the node answered with the new boot ID


@dataclass
class WaitResult:
    ok: bool
    elapsed: float
    state: JSONValue

    def __bool__(self) -> bool:
        return self.ok
