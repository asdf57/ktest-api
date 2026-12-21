"""The limits of a client: the guards that a caller turns on. ktest-api has no guards by itself.
The caller selects the values. The clients enforce them before they send a request or run a command.

    limits = ktest_api.Limits(read_only=True, kinds=frozenset({"Pod", "Node"}), max_items=500)
    k8s = ktest_api.Kubernetes("~/.kube/lab", limits=limits)

Limits() is no limit: each field is off.

Limits does not make node.run() or netns.run() safe. ktest-api cannot judge an arbitrary command. A
consumer that must be safe does not give node.run() or netns.run() to its users."""

import fnmatch
import posixpath
from dataclasses import dataclass
from typing import Literal, get_args

from .errors import InvalidValue, Refused

# The fields of Limits that hold path patterns.
PathField = Literal["allowed_file_paths", "allowed_certificate_paths"]


@dataclass(frozen=True)
class Limits:
    """The guards of a client. None (or False, or ()) is no limit.

    read_only: each named write action raises Refused before it reads, runs or sends anything: the
        actions of Kubernetes (apply, patch, delete, cordon, ...), node.reboot(), node.replace_file(),
        node.restore_file(), the actions of node.cri, and Osb.cold_boot(). The Kubernetes client also
        refuses each request other than GET, and a GET of the subresources exec, attach, portforward and
        proxy. node.run() and netns.run() run any command: read_only does not cover them.
    kinds: the Kubernetes client sends a request only for an object of these kinds. Logs are of the kind Pod.
    allowed_file_paths: node.file() reads only a path that matches one of these patterns. Each pattern is
        an fnmatch glob: "*" also matches "/". The match is case-sensitive. None: no file limit. (): no file.
        node.pull() copies only a directory that matches, and only the files in it that match.
    allowed_certificate_paths: node.certificate() reads only a path that matches one of these patterns. The
        patterns are as in allowed_file_paths. None: no certificate limit. (): no certificate.
    max_file_bytes: node.file() reads at most this many bytes. FileContent.truncated tells if the file
        is longer.
    max_items: each Kubernetes list holds at most this many objects (the API limit). Items.truncated
        tells if the API has more.
    max_entries: node.journal.entries() holds at most this many entries. It is the ceiling of the limit
        of entries(). It does not change keep of entries(). Journal.truncated tells if the journal has
        more.
    max_log_bytes: k8s.logs() and node.cri.logs() hold at most this many bytes of a container log.
        LogText.truncated tells if the log is longer.
    max_seconds: each node command and each Kubernetes request ends in at most this many seconds. The
        timeout of a call is the smaller of its own timeout and max_seconds.

    With a path limit, ktest-api also resolves the path on the node (realpath). The given path and the real
    path must both match a pattern.

    allowed_certificate_paths is separate from allowed_file_paths. node.certificate() gives only the
    subject, the issuer and the dates. node.file() gives the content. A file with a private key (for
    example kubelet-client-current.pem) can be in allowed_certificate_paths. It must not be in
    allowed_file_paths."""

    read_only: bool = False
    kinds: frozenset[str] | None = None
    allowed_file_paths: tuple[str, ...] | None = None
    allowed_certificate_paths: tuple[str, ...] | None = None
    max_file_bytes: int | None = None
    max_items: int | None = None
    max_entries: int | None = None
    max_log_bytes: int | None = None
    max_seconds: float | None = None

    def __post_init__(self) -> None:
        """Check the values.

        Raises:
            InvalidValue: a pattern of allowed_file_paths or allowed_certificate_paths does not start with
                "/", or a max_ value is less than 1."""
        for field in get_args(PathField):
            for pattern in self.path_patterns(field) or ():
                if not pattern.startswith("/"):
                    raise InvalidValue(f"{field}: {pattern!r} is not an absolute path pattern")
        for name in ("max_file_bytes", "max_items", "max_entries", "max_log_bytes"):
            value = getattr(self, name)
            if value is not None and value < 1:
                raise InvalidValue(f"{name} {value}: give 1 or more, or None for no limit")
        if self.max_seconds is not None and self.max_seconds <= 0:
            raise InvalidValue(f"max_seconds {self.max_seconds}: give more than 0, or None for no limit")

    def path_patterns(self, field: PathField) -> tuple[str, ...] | None:
        """The patterns of a path limit: allowed_file_paths or allowed_certificate_paths.

        Returns:
            The patterns, or None if the limit is off.

        Raises:
            Nothing."""
        return self.allowed_file_paths if field == "allowed_file_paths" else self.allowed_certificate_paths

    def path_refusal(self, path: str, field: PathField) -> str | None:
        """Tell why a path limit refuses the path. field is the limit: "allowed_file_paths" (node.file(),
        node.pull()) or "allowed_certificate_paths" (node.certificate()). It checks the text of the path only.

        Returns:
            The reason as text, or None if the limit allows the path. Without the limit (None), each
            path is allowed.

        Raises:
            Nothing."""
        patterns = self.path_patterns(field)
        if patterns is None:
            return None
        if not normalized(path):
            return f"give an absolute path without '.', '..' or '//' ({field})"
        if not any(fnmatch.fnmatchcase(path, p) for p in patterns):
            return f"the limits allow no such path ({field})"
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


def refuse_write(limits: Limits, where: str, call: str) -> None:
    """Enforce Limits.read_only for a named write action. The action calls it first: before it reads,
    runs or sends anything. `where` is the node or the object, `call` is the method, for example
    refuse_write(node.limits, "beelink", "reboot()").

    Raises:
        Refused: read_only is True. The message is "<where>: <call>: the limits refuse it (read_only)"."""
    if limits.read_only:
        raise Refused(f"{where}: {call}: the limits refuse it (read_only)")
