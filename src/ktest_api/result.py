"""The results of calls: command results, wait results, boots, handles and cut lists."""

import builtins
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from ._json import loads_dict, loads_list


@dataclass(frozen=True)
class LogText:
    """The log of a container, from k8s.logs() or node.cri.logs()."""

    text: str  # the log: at most max_bytes bytes, if the call gives max_bytes
    truncated: bool  # True if max_bytes cut the log; tail selects lines and never sets it


class Items[T](builtins.list[T]):
    """A list that tells if the source had more items than the list holds. A Kubernetes list returns it:
    k8s.list(), pods(), running_pods(), nodes(), workloads(), events().

    truncated is True if `limit` cut the list. The API then sends metadata.continue (or
    metadata.remainingItemCount above 0). Without a limit, it is False. The rule of ktest-api: limit and
    max_bytes set truncated; tail and keep select data and never set it.

    Items is a list: len(), iteration, == and the index work. A slice, a copy or sorted() of it is a
    plain list without truncated."""

    def __init__(self, items: Iterable[T] = (), truncated: bool = False) -> None:
        """Keep the items and the flag. Raises nothing."""
        super().__init__(items)
        self._truncated = truncated

    @property
    def truncated(self) -> bool:
        """Tells if the source had more items than the list holds.

        Returns:
            True if a limit cut the list, else False.

        Raises:
            Nothing."""
        return self._truncated


class Handle:
    """A change, with the old state in memory. undo() restores the old state now. A second undo()
    does nothing. Nothing calls undo() unless the caller calls it. If the process stops, the handle
    is lost."""

    def __init__(self, restore: Callable[[], None] | None = None) -> None:
        """Keep the function that restores the old state. None makes a Handle whose undo() does nothing.
        Raises nothing."""
        self._restore = restore

    def undo(self) -> None:
        """Restore the state from before the change. After an undo() that succeeds, a second undo() does
        nothing. If an undo() fails, the next undo() tries the whole restore again. The action that made
        the Handle tells what its undo() does:

        - k8s.apply(), k8s.namespace(): for each object, the newest first, apply the old object again, or
          delete an object that did not exist and wait up to 600 s until it is gone. An object that is
          gone already is not an error.
        - k8s.label(), k8s.annotate(), k8s.patch(), k8s.scale(), k8s.cordon(), k8s.uncordon(): set the old
          values of the changed keys with a merge patch.
        - node.replace_file(): node.restore_file(path) moves the saved original back.
        - A Handle of an action with ignore_not_found=True that found no object: nothing.

        Raises:
            NotFound: the object to restore is gone (KubeNotFound: the patched object, or the namespace
                of an object to apply again), or the saved original of replace_file() is gone.
            KubeError: the API does not know the kind, or refuses the call (a StatusError with .code).
            JSONError: the answer of the API is not a JSON object.
            CommandFailed: the move of restore_file() fails.
            Unreachable: the API or SSH does not answer.
            WaitTimeout: the API or the command does not answer in time, or a deleted object is still
                there after 600 s."""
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
        """Tells if the command succeeds.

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
    state: Any

    def __bool__(self) -> bool:
        """Returns ok: a WaitResult is true if the wait reached its condition. Raises nothing."""
        return self.ok
