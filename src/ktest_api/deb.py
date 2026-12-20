"""Files from Debian packages (.deb), without apt or dpkg. The code uses only the Python standard
library, so it also works in a small container (for example Alpine with python3).

    from ktest_api.deb import Repository

    repo = Repository("https://pkgs.k8s.io/core:/stable:/v1.31/deb/")
    pkg = repo.package("kubernetes-cni", arch="amd64")  # the newest version
    pkg.extract("/opt/cni/bin/portmap", "/tmp/portmap")

A repository is flat (as in the apt line "deb URL /") or has a suite and a component (as in
"deb URL bookworm main"). The client reads the Packages index of the repository (.xz, .gz or
plain), selects the package, downloads it, and checks its sha256 against the index.

Not supported: the GPG signature of the repository (the sha256 check only shows that the file is
the file of the index), credentials, and zstd packages on Python older than 3.14 (Ubuntu 21.10 and
later compresses its own packages with zstd).
"""

import gzip
import functools
import hashlib
import importlib
import io
import lzma
import os
import posixpath
import re
import shlex
import tarfile
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from functools import cached_property
from typing import TYPE_CHECKING, override

from . import _values
from .errors import CommandFailed, DebError

if TYPE_CHECKING:
    from .node import Node

_INDEXES = (("Packages.xz", lzma.decompress), ("Packages.gz", gzip.decompress), ("Packages", bytes))


class Package:
    """One .deb package: from a file, from a URL, or from Repository.package(). Nothing is read
    until a method needs the data."""

    def __init__(self, source: str, sha256: str = "", timeout: float = 120) -> None:
        self.source = source
        self.sha256 = sha256  # if set, the data of the package must have this sha256
        self.timeout = timeout

    @cached_property
    def _data(self) -> bytes:
        if re.match(r"https?://", self.source):
            data = _get(self.source, self.timeout)
        else:
            try:
                with open(self.source, "rb") as f:
                    data = f.read()
            except OSError as e:
                raise DebError(f"{self.source}: {e}") from e
        if self.sha256 and hashlib.sha256(data).hexdigest() != self.sha256:
            raise DebError(f"{self.source}: the sha256 is not {self.sha256} (the sha256 of the index)")
        return data

    @cached_property
    def _members(self) -> dict[str, bytes]:
        """The members of the ar archive: debian-binary, control.tar.*, data.tar.*."""
        data = self._data
        if not data.startswith(b"!<arch>\n"):
            raise DebError(f"{self.source}: not a .deb file (no ar header)")
        members: dict[str, bytes] = {}
        pos = 8
        while pos + 60 <= len(data):
            name = data[pos : pos + 16].decode().strip().rstrip("/")
            size = int(data[pos + 48 : pos + 58].decode().strip())
            members[name] = data[pos + 60 : pos + 60 + size]
            pos += 60 + size + size % 2  # each member starts at an even offset
        return members

    def _tar(self, prefix: str) -> tarfile.TarFile:
        for name, data in self._members.items():
            if name.startswith(prefix):
                return tarfile.open(fileobj=io.BytesIO(_decompress(self.source, name, data)))
        raise DebError(f"{self.source}: the package has no {prefix}*")

    @cached_property
    def _files(self) -> dict[str, tarfile.TarInfo]:
        with self._tar("data.tar") as tar:
            return {_path(m.name): m for m in tar.getmembers()}

    @cached_property
    def control(self) -> dict[str, str]:
        """The fields of the control file: Package, Version, Architecture, Depends, ..."""
        with self._tar("control.tar") as tar:
            member = next((m for m in tar.getmembers() if _path(m.name) == "/control"), None)
            f = tar.extractfile(member) if member else None
            if f is None:
                raise DebError(f"{self.source}: the package has no control file")
            return _fields(f.read().decode(errors="replace"))

    def files(self) -> list[str]:
        """The paths of the files in the package (no directories), sorted.

        Returns:
            The paths.

        Raises:
            DebError: the package cannot be read: the file or the URL fails, the sha256 is not correct,
                or the data is not a .deb file."""
        return sorted(p for p, m in self._files.items() if not m.isdir())

    def file(self, path: str) -> bytes | None:
        """The content of a file in the package. A link inside the package gives the file that it points to.

        Returns:
            The content, or None if the package does not have the file.

        Raises:
            DebError: the package cannot be read: the file or the URL fails, the sha256 is not correct,
                or the data is not a .deb file."""
        path = _path(path)
        for _ in range(16):
            member = self._files.get(path)
            if member is None:
                return None
            if not (member.issym() or member.islnk()):
                break
            target = member.linkname
            path = _path(target if member.islnk() or target.startswith("/") else posixpath.join(path, "..", target))
        else:
            return None
        with self._tar("data.tar") as tar:
            f = tar.extractfile(member.name)
            return f.read() if f else None

    def extract(self, path: str, dest: str) -> None:
        """Write a file of the package to dest, with the mode of the file.

        Raises:
            DebError: the package does not have the file. Also: the package cannot be read.
            OSError: dest cannot be written."""
        data = self.file(path)
        if data is None:
            raise DebError(f"{self.source}: the package has no file {path}")
        with open(dest, "wb") as f:
            f.write(data)
        mode = self._files[_path(path)].mode
        os.chmod(dest, mode & 0o7777 or 0o644)


class Repository:
    """An apt repository. Flat: Repository(url). With a suite: Repository(url, "bookworm", "main")."""

    def __init__(self, url: str, suite: str = "/", component: str = "main", timeout: float = 120) -> None:
        self.url = url.rstrip("/") + "/"
        self.suite = suite
        self.component = component
        self.timeout = timeout
        self._index: dict[str, list[dict[str, str]]] = {}

    def _entries(self, arch: str) -> list[dict[str, str]]:
        """The entries of the Packages index for the architecture."""
        if arch not in self._index:
            base = self.url
            if self.suite != "/":
                base += f"dists/{self.suite}/{self.component}/binary-{arch}/"
            self._index[arch] = [_fields(block) for block in _read_index(base, self.timeout).split("\n\n")]
        return self._index[arch]

    def versions(self, name: str, arch: str = "amd64") -> list[str]:
        """The versions of a package in the repository, the newest first.

        Returns:
            The versions. The list is empty if the repository does not have the package.

        Raises:
            DebError: the repository gives no Packages index."""
        found = {e.get("Version", "") for e in self._entries(arch) if _matches(e, name, arch)} - {""}
        return sorted(found, key=Version, reverse=True)

    def package(self, name: str, version: str = "", arch: str = "amd64") -> Package | None:
        """The package with this name, version and architecture. Without a version: the newest version.
        Nothing is downloaded until a method of the Package needs the data.

        Returns:
            The Package, or None if the repository does not have it.

        Raises:
            DebError: the repository gives no Packages index."""
        versions = [version] if version else self.versions(name, arch)
        for e in self._entries(arch):
            if versions and _matches(e, name, arch) and e.get("Version") == versions[0]:
                return Package(self.url + e.get("Filename", ""), sha256=e.get("SHA256", ""), timeout=self.timeout)
        return None


@dataclass(frozen=True)
class InstalledPackage:
    """A package that dpkg has installed on a node (node.dpkg.package, node.dpkg.packages)."""

    name: str
    version: str
    arch: str
    held: bool  # apt-mark hold: apt does not upgrade the package
    raw: dict[str, str] = field(default_factory=dict, compare=False, repr=False)  # the fields of DPKG_FORMAT


# The output of dpkg-query for node.dpkg.packages(): one line for each package.
DPKG_FORMAT = r"${Package}\t${Version}\t${Architecture}\t${db:Status-Abbrev}\n"


def parse_installed(text: str) -> list[InstalledPackage]:
    """The installed packages in the output of dpkg-query -W -f DPKG_FORMAT. The status has two
    letters: the selection (h: hold) and the state (i: installed). A package that is removed but
    has its config files (rc) is not installed."""
    found = []
    for line in text.splitlines():
        fields = line.split("\t")
        if len(fields) == 4 and fields[3][1:2] == "i":
            raw = dict(zip(("Package", "Version", "Architecture", "db:Status-Abbrev"), fields))
            found.append(InstalledPackage(fields[0], fields[1], fields[2], fields[3][:1] == "h", raw=raw))
    return found


def _matches(entry: dict[str, str], name: str, arch: str) -> bool:
    return entry.get("Package") == name and entry.get("Architecture") in (arch, "all") and "Filename" in entry


def _read_index(base: str, timeout: float) -> str:
    """The text of the Packages index at base: the first form that the server has."""
    errors = []
    for name, decompress in _INDEXES:
        try:
            return decompress(_get(base + name, timeout)).decode(errors="replace")
        except DebError as e:
            errors.append(str(e))
    raise DebError(f"{base}: no Packages index: " + "; ".join(errors))


def _get(url: str, timeout: float) -> bytes:
    try:
        with urllib.request.urlopen(urllib.request.Request(url), timeout=timeout) as res:
            return bytes(res.read())
    except urllib.error.HTTPError as e:
        raise DebError(f"GET {url}: {e.code} {e.reason}") from e
    except (urllib.error.URLError, OSError) as e:
        raise DebError(f"GET {url}: {e}") from e


def _decompress(source: str, name: str, data: bytes) -> bytes:
    if name.endswith(".zst"):
        try:
            zstd = importlib.import_module("compression.zstd")  # Python 3.14 and later
        except ImportError as e:
            raise DebError(f"{source}: {name} is zstd; Python 3.14 or later reads zstd") from e
        return bytes(zstd.decompress(data))
    return data  # tarfile reads gz, xz, bz2 and plain tar itself


def _path(name: str) -> str:
    """The absolute path of a member name: ./opt/cni/bin/x -> /opt/cni/bin/x."""
    return posixpath.normpath("/" + name.lstrip("./")) if name not in (".", "./") else "/"


def _fields(text: str) -> dict[str, str]:
    """The fields of a control block. A continuation line starts with a space."""
    fields: dict[str, str] = {}
    key = ""
    for line in text.splitlines():
        if line[:1] in (" ", "\t") and key:
            fields[key] += "\n" + line.strip()
        elif ":" in line:
            key, _, value = line.partition(":")
            fields[key] = value.strip()
    return fields


@functools.total_ordering
class Version:
    """A Debian version, in the order of dpkg (dpkg --compare-versions): the epoch, then the upstream
    version, then the revision. In each part, digits compare as numbers, and "~" is lower than all
    other text: 1.0~rc1 < 1.0 < 1.0a < 1.0.1 < 1.10 < 1:0.1. A Version compares with a Version or a
    string: Version(pkg.version) >= "1.5"."""

    def __init__(self, version: str) -> None:
        self.text = version
        epoch, _, rest = version.partition(":") if ":" in version else ("0", "", version)
        upstream, _, revision = rest.rpartition("-") if "-" in rest else (rest, "", "0")
        self._parts = (int(epoch or 0), _split(upstream), _split(revision))

    def __lt__(self, other: "Version | str") -> bool:
        return self._parts < _version(other)._parts

    @override
    def __eq__(self, other: object) -> bool:
        if not isinstance(other, (Version, str)):
            return NotImplemented
        return self._parts == _version(other)._parts

    @override
    def __hash__(self) -> int:
        return hash(repr(self._parts))

    @override
    def __str__(self) -> str:
        return self.text

    @override
    def __repr__(self) -> str:
        return f"Version({self.text!r})"


def _version(value: "Version | str") -> Version:
    return value if isinstance(value, Version) else Version(value)


def _split(text: str) -> list[tuple[list[int], int]]:
    """The parts of a version: alternate text and number. The text is a list of weights: "~" < end <
    letters < other characters."""
    out = []
    for letters, digits in re.findall(r"(\D*)(\d*)", text):
        weights = [-1 if c == "~" else ord(c) if c.isalpha() else ord(c) + 256 for c in letters]
        out.append((weights + [0], int(digits or 0)))
    return out


class Dpkg:
    """The dpkg database of a node (node.dpkg): the installed packages and their files."""

    def __init__(self, node: "Node") -> None:
        self._node = node

    def packages(self, pattern: str = "*") -> "list[InstalledPackage]":
        """The packages that dpkg has installed on the node, whose names match the glob pattern (as
        dpkg-query -W takes it, for example "kube*"). Needs no sudo.

        Returns:
            The installed packages. The list is empty if none match.

        Raises:
            InvalidValue: the pattern is not a package name or glob.
            CommandFailed: dpkg-query fails, for example if the node has no dpkg.
            Error: SSH does not reach the node, or the command does not end in time."""
        cmd = ["dpkg-query", "-W", "-f", DPKG_FORMAT, "--", _values.package_pattern(pattern)]
        res = self._node.run(cmd, check=False)
        if res.rc not in (0, 1):  # 1: no package matches the pattern
            raise CommandFailed(self._node.name, shlex.join(cmd), res)
        return parse_installed(res.stdout)

    def package(self, name: str) -> "InstalledPackage | None":
        """The installed package with this name (or name:arch).

        Returns:
            The InstalledPackage, or None if it is not installed.

        Raises:
            InvalidValue: name is not a package name.
            CommandFailed: dpkg-query fails, for example if the node has no dpkg.
            Error: SSH does not reach the node, or the command does not end in time."""
        found = self.packages(_values.package_name(name))
        return next((p for p in found if name in (p.name, f"{p.name}:{p.arch}")), None)

    def package_of(self, path: str) -> str | None:
        """The name of the installed package that has the file at path. dpkg knows the path as the package
        lists it: with a merged /usr, ask for /usr/bin/x, not /bin/x.

        Returns:
            The package name, or None if no package has the file.

        Raises:
            CommandFailed: dpkg-query fails for another reason than "no package".
            Error: SSH does not reach the node, or the command does not end in time."""
        cmd = ["dpkg-query", "-S", "--", path]
        res = self._node.run(cmd, check=False)
        if res.rc not in (0, 1):
            raise CommandFailed(self._node.name, shlex.join(cmd), res)
        for line in res.lines():
            names, _, found = line.rpartition(": ")
            if found == path and not names.startswith("diversion "):
                return names.split(", ")[0]
        return None

    def files(self, name: str) -> "list[str] | None":
        """The paths that the installed package has, as dpkg lists them (directories included).

        Returns:
            The paths, or None if the package is not installed.

        Raises:
            InvalidValue: name is not a package name.
            CommandFailed: dpkg-query fails for another reason than "not installed".
            Error: SSH does not reach the node, or the command does not end in time."""
        cmd = ["dpkg-query", "-L", "--", _values.package_name(name)]
        res = self._node.run(cmd, check=False)
        if res.rc == 1:
            return None
        if res.rc != 0:
            raise CommandFailed(self._node.name, shlex.join(cmd), res)
        return [line for line in res.lines() if line not in ("", "/.")]
