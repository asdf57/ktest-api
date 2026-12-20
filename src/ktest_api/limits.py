"""The limits of a client: the guards that a caller turns on. ktest-api has no guards by itself.
The caller selects the values. The clients enforce them before they send a request or run a command.

    limits = ktest_api.Limits(read_only=True, kinds=frozenset({"Pod", "Node"}), max_items=500)
    k8s = ktest_api.Kubernetes("~/.kube/lab", limits=limits)

Limits() is no limit: each field is off.

Limits does not make node.run() safe. ktest-api cannot judge an arbitrary command. A consumer that must
be safe does not give node.run() to its users."""

import fnmatch
import posixpath
from dataclasses import dataclass

from .errors import InvalidValue


@dataclass(frozen=True)
class Limits:
    """The guards of a client. None (or False, or ()) is no limit.

    read_only: the Kubernetes client refuses each request other than GET, and a GET of the
        subresources exec, attach, portforward and proxy.
    kinds: the Kubernetes client sends a request only for an object of these kinds. Logs are of the kind Pod.
    allowed_file_paths: node.file() reads only a path that matches one of these patterns. Each pattern is
        an fnmatch glob: "*" also matches "/". The match is case-sensitive. None: no file limit. (): no file.
    max_file_bytes: node.file() reads at most this many bytes. It tells if the file is longer.
    max_items: each Kubernetes list gets at most this many objects (the API limit).
    max_entries: journalctl sends at most this many entries (-n).
    max_log_bytes: the API sends at most this many bytes of a pod log (limitBytes).
    max_seconds: each node command and each Kubernetes request ends in at most this many seconds. The
        timeout of a call is the smaller of its own timeout and max_seconds.

    With allowed_file_paths, node.file() also resolves the path on the node (realpath). The given path
    and the real path must both match a pattern."""

    read_only: bool = False
    kinds: frozenset[str] | None = None
    allowed_file_paths: tuple[str, ...] | None = None
    max_file_bytes: int | None = None
    max_items: int | None = None
    max_entries: int | None = None
    max_log_bytes: int | None = None
    max_seconds: float | None = None

    def __post_init__(self) -> None:
        """Check the values.

        Raises:
            InvalidValue: a pattern of allowed_file_paths does not start with "/", or a max_ value is less
                than 1."""
        for pattern in self.allowed_file_paths or ():
            if not pattern.startswith("/"):
                raise InvalidValue(f"allowed_file_paths: {pattern!r} is not an absolute path pattern")
        for name in ("max_file_bytes", "max_items", "max_entries", "max_log_bytes"):
            value = getattr(self, name)
            if value is not None and value < 1:
                raise InvalidValue(f"{name} {value}: give 1 or more, or None for no limit")
        if self.max_seconds is not None and self.max_seconds <= 0:
            raise InvalidValue(f"max_seconds {self.max_seconds}: give more than 0, or None for no limit")

    def file_refusal(self, path: str) -> str | None:
        """Tell why node.file() does not read the path. It checks the text of the path only.

        Returns:
            The reason as text, or None if the limits allow the path.

        Raises:
            Nothing."""
        if not normalized(path):
            return "give an absolute path without '.', '..' or '//'"
        if self.allowed_file_paths is not None and not any(
            fnmatch.fnmatchcase(path, p) for p in self.allowed_file_paths
        ):
            return "the limits allow no such path (allowed_file_paths)"
        return None


def normalized(path: str) -> bool:
    """Tell if a path is absolute and normalized: no ".", "..", "//" or "/" at the end.

    Returns:
        True if posixpath.normpath() gives the same path and the path starts with one "/".

    Raises:
        Nothing."""
    return path.startswith("/") and not path.startswith("//") and posixpath.normpath(path) == path


def at_most[N: (int, float)](value: N | None, limit: N | None) -> N | None:
    """The smaller of a value of the caller and a limit. None is no value, or no limit.

    Returns:
        The smaller value, the one that is not None, or None if both are None.

    Raises:
        Nothing."""
    if value is None:
        return limit
    if limit is None:
        return value
    return min(value, limit)
