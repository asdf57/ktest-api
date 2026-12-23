"""The limits of a client: the guards that a caller turns on. ktest-api has no guards by itself.
The caller selects the values. The clients enforce them before they send a request or run a command.

    limits = ktest_api.Limits(read_only=True, kinds=frozenset({"Pod", "Node"}), max_seconds=30)
    k8s = ktest_api.Kubernetes("~/.kube/lab", limits=limits)

By default nothing is limited: Limits() turns each field off. A call has a fixed timeout or its own
timeout= parameter. A call that can return much data has its own size parameter (limit=, tail=,
max_bytes=).

The rule of read_only: no named call of ktest-api changes the site. node.run() and netns.run() are outside.

Limits does not make node.run() or netns.run() safe. ktest-api cannot judge an arbitrary command. A
consumer that must be safe does not give node.run() or netns.run() to its users."""

import fnmatch
import math
import posixpath
from dataclasses import dataclass
from typing import Literal, get_args

from . import _values
from .errors import InvalidValue, Refused

# The fields of Limits that hold path patterns.
PathField = Literal["allowed_file_paths", "allowed_certificate_paths"]


@dataclass(frozen=True)
class Limits:
    """The guards of a client. None, or False for read_only, is no limit. An empty value is a limit: ()
    allows no path, and an empty set of kinds allows no kind.

    read_only: each named write action raises Refused before it reads, runs or sends anything: the
        actions of Kubernetes (apply, patch, delete, cordon, ...), node.reboot(), node.replace_file(),
        node.restore_file(), the actions of node.cri, Osb.cold_boot() and Ansible.play(). The Kubernetes
        client also refuses each request other than GET, and a GET of the subresources exec, attach,
        portforward and proxy. It allows two proxy paths of a node: the GET of the stats summary
        (k8s.usage()) and of the configuration of the kubelet (k8s.kubelet_config()).
        node.run() and netns.run() run any command: read_only does not cover them.
    kinds: the Kubernetes client sends a request only for an object of these kinds. Logs are of the kind Pod.
    allowed_file_paths: node.file() reads only a path that matches one of these patterns. Each pattern is
        an fnmatch glob: "*" also matches "/". The match is case-sensitive. None: no file limit. (): no file.
        node.pull() copies only a directory that matches, and only the files in it that match.
        node.has_file(), node.real_path(), node.dpkg.package_of() and node.systemd.boot_timeline(files=)
        take only a path that matches. node.sysctl() and node.conntrack() read only files that match.
    allowed_certificate_paths: node.certificate() reads only a path that matches one of these patterns. The
        patterns are as in allowed_file_paths. None: no certificate limit. (): no certificate.
    max_seconds: each node command and each Kubernetes request ends in at most this many seconds. The
        timeout of a call is the smaller of its own timeout and max_seconds. The node also ends each node
        command: `timeout -k 2 <seconds>` comes before the command and before sudo. It covers only the node
        commands and the Kubernetes requests: not Concourse, Osb, Registry, Deb or Ansible.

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
    max_seconds: float | None = None

    def __post_init__(self) -> None:
        """Check the values. A list, a tuple, a set or a frozenset of str is a valid value of kinds and of the
        path fields: Limits keeps kinds as a frozenset and the paths as a tuple. Returns nothing.

        Raises:
            TypeError: read_only is not a bool; kinds, allowed_file_paths or allowed_certificate_paths is
                not None or a collection of str (a str is not a collection here); or max_seconds is not None
                or a number.
            InvalidValue: a pattern of allowed_file_paths or allowed_certificate_paths does not start with
                "/", or max_seconds is 0 or less."""
        if not isinstance(self.read_only, bool):
            raise TypeError(f"read_only must be a bool, not {type(self.read_only).__name__}")
        if self.kinds is not None:
            object.__setattr__(self, "kinds", frozenset(_strings(self.kinds, "kinds")))
        for field in get_args(PathField):
            patterns = self.path_patterns(field)
            if patterns is None:
                continue
            object.__setattr__(self, field, tuple(_strings(patterns, field)))
            for pattern in self.path_patterns(field) or ():
                if not pattern.startswith("/"):
                    raise InvalidValue(f"{field}: {pattern!r} is not an absolute path pattern")
        seconds = self.max_seconds
        if seconds is not None and (not isinstance(seconds, (int, float)) or isinstance(seconds, bool)):
            raise TypeError(f"max_seconds must be a number or None, not {type(seconds).__name__}")
        if seconds is not None and not (math.isfinite(seconds) and seconds > 0):
            raise InvalidValue(f"max_seconds {seconds}: give a finite number more than 0, or None for no limit")

    def path_patterns(self, field: PathField) -> tuple[str, ...] | None:
        """The patterns of a path limit: allowed_file_paths or allowed_certificate_paths.

        Returns:
            The patterns, or None if the limit is off.

        Raises:
            TypeError: field is not a str.
            InvalidValue: field is not "allowed_file_paths" or "allowed_certificate_paths"."""
        _values.one_of(field, get_args(PathField), "path limit field")
        return self.allowed_file_paths if field == "allowed_file_paths" else self.allowed_certificate_paths

    def path_refusal(self, path: str, field: PathField) -> str | None:
        """The reason why a path limit refuses the path. field is the limit: "allowed_file_paths" (node.file()
        and the other path questions of a node) or "allowed_certificate_paths" (node.certificate()). It checks
        the text of the path only. A path with a NUL character or a lone surrogate is refused.

        Returns:
            The reason as text, or None if the limit allows the path. Without the limit (None), each
            path is allowed.

        Raises:
            TypeError: path or field is not a str.
            InvalidValue: field is not "allowed_file_paths" or "allowed_certificate_paths"."""
        _values.text(path, "path")
        patterns = self.path_patterns(field)
        if patterns is None:
            return None
        if "\x00" in path:
            return f"the path has a NUL character ({field})"
        try:
            path.encode()
        except UnicodeEncodeError:
            return f"the path has a character that is not valid Unicode ({field})"
        if not normalized(path):
            return f"give an absolute path without '.', '..' or '//' ({field})"
        if not any(fnmatch.fnmatchcase(path, p) for p in patterns):
            return f"the limits allow no such path ({field})"
        return None


def _strings(value: object, field: str) -> list[str]:
    """Returns the items of a list, a tuple, a set or a frozenset of str. A str is not a collection here:
    "Pod" must not become a substring test. Raises TypeError if the value is not such a collection, or an
    item is not a str."""
    if not isinstance(value, (list, tuple, set, frozenset)):
        raise TypeError(f"{field} must be a collection of str, not {type(value).__name__}")
    for item in value:
        if not isinstance(item, str):
            raise TypeError(f"an item of {field} must be a str, not {type(item).__name__}")
    return list(value)


def normalized(path: str) -> bool:
    """The check that a path is absolute and normalized: no ".", "..", "//" or "/" at the end.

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


def refuse_kind(limits: Limits, kind: str) -> None:
    """Enforce Limits.kinds for one Kubernetes kind before any request goes out.

    Raises:
        Refused: kinds is set and does not have `kind`."""
    if limits.kinds is not None and kind not in limits.kinds:
        allowed = ", ".join(sorted(limits.kinds))
        raise Refused(f"kind {kind}: the limits allow only the kinds {allowed} (kinds)")
