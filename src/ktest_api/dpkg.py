"""Installed Debian packages and apt history on a node (node.dpkg), and Debian version comparison."""

import datetime
import functools
import re
import shlex
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, override

from . import _values
from ._stderr import path_not_there
from ._util import raw_data
from .errors import CommandFailed, InvalidValue, JSONError, Refused

if TYPE_CHECKING:
    from .node import Node


@dataclass(frozen=True)
class InstalledPackage:
    """A package that dpkg has installed on a node (node.dpkg.package, node.dpkg.packages)."""

    name: str
    version: str
    arch: str
    held: bool  # apt-mark hold: apt does not upgrade the package
    raw: dict[str, str] | None = field(default=None, compare=False, repr=False)  # the fields of DPKG_FORMAT


# The output of dpkg-query for node.dpkg.packages(): one line for each package.
DPKG_FORMAT = r"${Package}\t${Version}\t${Architecture}\t${db:Status-Abbrev}\n"


def parse_installed(text: str, raw: bool = False) -> list[InstalledPackage]:
    """The installed packages in the output of dpkg-query -W -f DPKG_FORMAT. The status has two
    letters: the selection (h: hold) and the state (i: installed). A package that is removed but
    has its config files (rc) is not installed.
    raw=True: .raw holds what the source sent. Else .raw is None.

    Returns:
        The installed packages. The function skips an empty line. Empty text gives [].

    Raises:
        JSONError: a line does not have 4 fields, or its status does not have 2 or 3 letters.
        TypeError: raw is not a bool. Nothing runs."""
    _values.boolean(raw, "raw")
    found = []
    for line in text.splitlines():
        if not line:
            continue
        fields = line.split("\t")
        if len(fields) != 4 or not 2 <= len(fields[3]) <= 3:
            raise JSONError(f"dpkg-query: a line of a wrong form: {line!r}")
        if fields[3][1:2] == "i":
            data = dict(zip(("Package", "Version", "Architecture", "db:Status-Abbrev"), fields))
            found.append(InstalledPackage(fields[0], fields[1], fields[2], fields[3][:1] == "h", raw_data(raw, data)))
    return found


@dataclass(frozen=True)
class AptChange:
    """One package of an apt history event (node.dpkg.history)."""

    action: str  # "install", "upgrade", "downgrade", "reinstall", "remove" or "purge"
    package: str
    arch: str  # "" if the log has no architecture
    old_version: str  # "" for install
    new_version: str  # "" for remove and purge
    automatic: bool  # apt installed the package as a dependency


@dataclass(frozen=True)
class AptEvent:
    """One apt run in /var/log/apt/history.log (node.dpkg.history). The times are the local time of the node,
    without a time zone, as apt writes them."""

    start: datetime.datetime  # Start-Date
    end: datetime.datetime | None  # End-Date; None if apt did not write it (apt stopped)
    commandline: str  # Commandline; "" if the log has none
    requested_by: str  # the user of Requested-By, without the uid; "" if the log has none
    changes: list[AptChange]
    error: str  # Error; "" if apt had no error
    raw: dict[str, str] | None = field(default=None, compare=False, repr=False)  # the fields of the stanza


# The lists of an apt history stanza, and the action of each list.
APT_ACTIONS = {
    "Install": "install",
    "Upgrade": "upgrade",
    "Downgrade": "downgrade",
    "Reinstall": "reinstall",
    "Remove": "remove",
    "Purge": "purge",
}
# The files of the apt history, and one package of a list: "libjq1:amd64 (1.7.1-6, automatic)".
APT_HISTORY = ["find", "/var/log/apt", "-maxdepth", "1", "-type", "f", "-name", "history.log*"]
_APT_PACKAGE = re.compile(r"([^\s,()]+) \(([^()]*)\)")
_APT_TIME = "%Y-%m-%d %H:%M:%S"


def _apt_time(value: str) -> datetime.datetime:
    """Returns the time of a Start-Date or End-Date ("2026-12-20  21:49:58"). Raises ValueError if the form is
    wrong."""
    return datetime.datetime.strptime(" ".join(value.split()), _APT_TIME)


def _apt_changes(action: str, value: str) -> list[AptChange]:
    """Returns the packages of one list of a stanza. Raises JSONError if an entry has no version."""
    found = []
    for name, versions in _APT_PACKAGE.findall(value):
        words = versions.split(", ")
        automatic = words[-1] == "automatic"
        words = words[:-1] if automatic else words
        if not words:
            raise JSONError(f"the apt history: a package entry has no version: {name} ({versions})")
        package, _, arch = name.partition(":")
        old = "" if action == "install" else words[0]
        new = "" if action in ("remove", "purge") else words[-1]
        found.append(AptChange(action, package, arch, old, new, automatic))
    return found


def parse_apt_history(text: str, node: str = "", raw: bool = False) -> list[AptEvent]:
    """The events of the apt history logs (the text of history.log and its rotated files, one after
    the other). A blank line ends a stanza.
    raw=True: .raw holds what the source sent. Else .raw is None.

    Returns:
        The events, newest first by Start-Date. Empty text gives [].

    Raises:
        JSONError: a stanza has no Start-Date, or a Start-Date or End-Date has a wrong form.
        TypeError: raw is not a bool. Nothing runs."""
    _values.boolean(raw, "raw")
    events = []
    for stanza in re.split(r"\n\s*\n", text):
        fields: dict[str, str] = {}
        for line in stanza.splitlines():
            key, sep, value = line.partition(": ")
            if sep:
                fields[key.strip()] = value.strip()
        if not stanza.strip():
            continue
        if "Start-Date" not in fields:
            raise JSONError(f"{node}: the apt history: a stanza without Start-Date: {stanza[:100]!r}")
        try:
            start = _apt_time(fields.get("Start-Date", ""))
            end = _apt_time(fields["End-Date"]) if "End-Date" in fields else None
        except ValueError as e:
            raise JSONError(f"{node}: the apt history: a date of a wrong form: {e}") from e
        changes = [c for key, action in APT_ACTIONS.items() for c in _apt_changes(action, fields.get(key, ""))]
        events.append(
            AptEvent(
                start=start,
                end=end,
                commandline=fields.get("Commandline", ""),
                requested_by=fields.get("Requested-By", "").split(" (")[0],
                changes=changes,
                error=fields.get("Error", ""),
                raw=raw_data(raw, fields),
            )
        )
    events.sort(key=lambda e: e.start, reverse=True)
    return events


@functools.total_ordering
class Version:
    """A Debian version, in the order of dpkg (dpkg --compare-versions): the epoch, then the upstream
    version, then the revision. In each part, digits compare as numbers, and "~" is lower than all
    other text: 1.0~rc1 < 1.0 < 1.0a < 1.0.1 < 1.10 < 1:0.1. A Version compares with a Version or a
    string: Version(pkg.version) >= "1.5"."""

    def __init__(self, version: str) -> None:
        """Parse the version. Each text that has a numeric epoch (or no epoch) is a version. Raises
        TypeError if version is not a str, and InvalidValue if the epoch (before the first ":") is not a
        number."""
        _values.text(version, "version")
        self.text = version
        if ":" in version:
            epoch, _, rest = version.partition(":")
            if not epoch or not (epoch.isascii() and epoch.isdigit()):
                raise InvalidValue(f"not a Debian version: {version!r}: the epoch is not a number")
        else:
            epoch, rest = "0", version
        upstream, _, revision = rest.rpartition("-") if "-" in rest else (rest, "", "0")
        self._parts = (int(epoch), _split(upstream), _split(revision))

    def __lt__(self, other: object) -> bool:
        """Returns True if this version is lower than other, and NotImplemented for another type. Raises
        InvalidValue if other is a str with an epoch that is not a number."""
        if not isinstance(other, (Version, str)):
            return NotImplemented
        return self._parts < _version(other)._parts

    @override
    def __eq__(self, other: object) -> bool:
        """Returns True if the versions are equal in the order of dpkg ("1.0" == "1.0-0"), and
        NotImplemented for another type. Raises InvalidValue if other is a str with an epoch that is not a
        number."""
        if not isinstance(other, (Version, str)):
            return NotImplemented
        return self._parts == _version(other)._parts

    @override
    def __hash__(self) -> int:
        """Returns the hash of the parsed version. Equal versions have the same hash. Raises nothing."""
        return hash(repr(self._parts))

    @override
    def __str__(self) -> str:
        """Returns the text of the version as it was given. Raises nothing."""
        return self.text

    @override
    def __repr__(self) -> str:
        """Returns Version('<text>'). Raises nothing."""
        return f"Version({self.text!r})"


def _version(value: "Version | str") -> Version:
    """Returns the value as a Version. Raises InvalidValue if a str has an epoch that is not a number."""
    return value if isinstance(value, Version) else Version(value)


def _split(text: str) -> list[tuple[list[int], int]]:
    """Returns the parts of a version: alternate text and number. The text is a list of weights: "~" <
    end < letters < other characters. Raises nothing."""
    out = []
    for letters, digits in re.findall(r"(\D*)(\d*)", text):
        weights = [-1 if c == "~" else ord(c) if c.isalpha() else ord(c) + 256 for c in letters]
        out.append((weights + [0], int(digits or 0)))
    return out


class Dpkg:
    """The dpkg database of a node (node.dpkg): the installed packages and their files."""

    def __init__(self, node: "Node") -> None:
        """Keep the node. The constructor runs no command. Raises nothing."""
        self._node = node

    def packages(self, pattern: str = "*", raw: bool = False) -> "list[InstalledPackage]":
        """The packages that dpkg has installed on the node, whose names match the glob pattern (as
        dpkg-query -W takes it, for example "kube*"). dpkg-query runs as the SSH user, with no sudo.
        raw=True: .raw holds what the source sent. Else .raw is None.

        Returns:
            The installed packages. The list is empty if none match (dpkg-query exits 1).

        Raises:
            InvalidValue: the pattern is not a package name or glob. Nothing runs.
            TypeError: raw is not a bool, or the pattern is not a str. Nothing runs.
            CommandFailed: dpkg-query exits with a code other than 0 and 1, for example if the node has no
                dpkg.
            JSONError: dpkg-query exits with 0 and prints no line, or a line has a wrong form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time."""
        _values.boolean(raw, "raw")
        cmd = ["dpkg-query", "-W", "-f", DPKG_FORMAT, "--", _values.package_pattern(pattern)]
        res = self._node.run(cmd, check=False)
        if res.rc not in (0, 1):  # 1: no package matches the pattern
            raise CommandFailed(self._node.name, shlex.join(cmd), res)
        if res.rc == 0 and not res.stdout.strip():  # 0: a package matches, so dpkg-query prints its line
            raise JSONError(f"{self._node.name}: {shlex.join(cmd)}: exit code 0 and no line")
        return parse_installed(res.stdout, raw)

    def package(self, name: str, raw: bool = False) -> "InstalledPackage | None":
        """The installed package with this name (or name:arch). dpkg-query runs as the SSH user, with no sudo.
        raw=True: .raw holds what the source sent. Else .raw is None.

        Returns:
            The InstalledPackage, or None if it is not installed. A package that is removed but has its
            config files (rc) is not installed.

        Raises:
            InvalidValue: name is not a package name. Nothing runs.
            TypeError: raw is not a bool, or name is not a str. Nothing runs.
            CommandFailed: dpkg-query exits with a code other than 0 and 1, for example if the node has no
                dpkg.
            JSONError: dpkg-query exits with 0 and prints no line, or a line has a wrong form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time."""
        _values.boolean(raw, "raw")
        found = self.packages(_values.package_name(name), raw)
        return next((p for p in found if name in (p.name, f"{p.name}:{p.arch}")), None)

    def package_of(self, path: str) -> str | None:
        """The name of the installed package that has the file at path. dpkg knows the path as the package
        lists it: with a merged /usr, ask for /usr/bin/x, not /bin/x. dpkg-query runs as the SSH user, with
        no sudo.
        The Limits of the node apply: with allowed_file_paths, the path must be normalized and match a
        pattern. The check uses the text of the path only: dpkg reads its database, not the file, so the
        path is not resolved.

        Returns:
            The package name (the first one if more packages list the file), or None if no package has
            the file. A diversion line does not count.

        Raises:
            InvalidValue: the path is not an absolute path, or it has a NUL or a lone surrogate. Nothing runs.
            TypeError: the path is not a str. Nothing runs.
            Refused: the limits refuse the path. Nothing runs.
            CommandFailed: dpkg-query exits with a code other than 0 and 1 ("no package").
            JSONError: dpkg-query exits with 0, and no line of its output is about the path.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time."""
        why = self._node.limits.path_refusal(_values.absolute_path(path, "the path"), "allowed_file_paths")
        if why:
            raise Refused(f"{self._node.name}: package_of({path}): {why}")
        cmd = ["dpkg-query", "-S", "--", path]
        res = self._node.run(cmd, check=False)
        if res.rc not in (0, 1):
            raise CommandFailed(self._node.name, shlex.join(cmd), res)
        lines = [line.rpartition(": ") for line in res.lines()]
        for names, _, found in lines:
            if found == path and not names.startswith("diversion "):
                return names.split(", ")[0]
        if res.rc == 0 and not any(names.startswith("diversion ") for names, _, _ in lines):
            raise JSONError(f"{self._node.name}: {shlex.join(cmd)}: no line about the path: {res.stdout[:200]!r}")
        return None

    def files(self, name: str) -> "list[str] | None":
        """The paths that the installed package has, as dpkg lists them (directories included). dpkg-query
        runs as the SSH user, with no sudo.

        Returns:
            The paths, or None if the package is not installed (dpkg-query exits 1).

        Raises:
            InvalidValue: name is not a package name. Nothing runs.
            TypeError: name is not a str. Nothing runs.
            CommandFailed: dpkg-query exits with a code other than 0 and 1 ("not installed").
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time."""
        cmd = ["dpkg-query", "-L", "--", _values.package_name(name)]
        res = self._node.run(cmd, check=False)
        if res.rc == 1:
            return None
        if res.rc != 0:
            raise CommandFailed(self._node.name, shlex.join(cmd), res)
        return [line for line in res.lines() if line not in ("", "/.")]

    def history(
        self, since: datetime.datetime | None = None, package: str | None = None, raw: bool = False
    ) -> "list[AptEvent]":
        """The apt runs of the apt history: /var/log/apt/history.log and its rotated files (.gz).
        Two exact commands run as the SSH user, with no sudo (apt makes the files readable for all):
        `find /var/log/apt -maxdepth 1 -type f -name history.log*` and `zcat -f -- <the files>`.
        The times are the local time of the node, without a time zone, as apt writes them.
        since: only the events that start at this time or later. Give a datetime without a time zone, in
        the local time of the node.
        package: only the events that change this package (a name, or name:arch).
        raw=True: .raw holds what the source sent. Else .raw is None.

        Returns:
            The events, newest first. The list is empty if the node has no apt history, or if no event
            matches.

        Raises:
            InvalidValue: package is not a package name; since has a time zone. Nothing runs.
            TypeError: raw is not a bool, package is not a str or None, or since is not a datetime or None.
                Nothing runs.
            CommandFailed: find fails for a cause other than a missing /var/log/apt, or zcat fails.
            JSONError: a stanza of the log has no Start-Date, or a date has a wrong form.
            Unreachable: SSH does not reach the node.
            WaitTimeout: a command does not end in time."""
        _values.boolean(raw, "raw")
        if package is not None:
            _values.package_name(package)
        if since is not None and _values.instance(since, datetime.datetime, "since").tzinfo is not None:
            raise InvalidValue(f"since {since} has a time zone: give the local time of the node, without a zone")
        res = self._node.run(APT_HISTORY, check=False)
        if res.rc != 0 and not (res.rc == 1 and path_not_there(res.rc, res.stderr)):
            raise CommandFailed(self._node.name, shlex.join(APT_HISTORY), res)
        files = sorted(res.lines() if res.rc == 0 else [])
        if not files:
            return []
        text = self._node.run(["zcat", "-f", "--", *files]).stdout
        events = parse_apt_history(text, self._node.name, raw)
        return [
            e
            for e in events
            if (since is None or e.start >= since)
            and (package is None or any(package in (c.package, f"{c.package}:{c.arch}") for c in e.changes))
        ]
