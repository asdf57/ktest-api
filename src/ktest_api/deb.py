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
import http.client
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
import zlib
from dataclasses import dataclass, field
from functools import cached_property
from typing import TYPE_CHECKING, override

from . import _values
from .errors import CommandFailed, DebError, Error, InvalidValue, NotFound
from ._util import no_answer

if TYPE_CHECKING:
    from .node import Node

TAR_ERRORS = (tarfile.TarError, EOFError, OSError, zlib.error, lzma.LZMAError)  # a damaged archive
_INDEXES = (("Packages.xz", lzma.decompress), ("Packages.gz", gzip.decompress), ("Packages", bytes))


class Package:
    """One .deb package: from a file, from a URL, or from Repository.package(). Nothing is read
    until a method needs the data."""

    def __init__(self, source: str, sha256: str = "", timeout: float = 120) -> None:
        """source: a file path or an http(s) URL. sha256: if set, the data of the package must have this
        sha256. timeout: the seconds for the download. The constructor reads nothing. A method that reads
        the package raises NotFound if the file or the URL does not exist. Raises nothing."""
        self.source = source
        self.sha256 = sha256  # if set, the data of the package must have this sha256
        self.timeout = timeout

    @cached_property
    def _data(self) -> bytes:
        """Returns the bytes of the package, from the URL or the file. The value is kept after the first
        success. Raises NotFound if the file does not exist or the URL gives 404; DebError if the server
        refuses the URL, the file cannot be read, or the sha256 is wrong; Unreachable or WaitTimeout if the
        server does not answer."""
        if re.match(r"https?://", self.source):
            data = _get(self.source, self.timeout)
        else:
            try:
                with open(self.source, "rb") as f:
                    data = f.read()
            except FileNotFoundError as e:
                raise NotFound(f"{self.source}: no such file") from e
            except OSError as e:
                raise DebError(f"{self.source}: {e}") from e
        if self.sha256 and hashlib.sha256(data).hexdigest() != self.sha256:
            raise DebError(f"{self.source}: the sha256 is not {self.sha256} (the sha256 of the index)")
        return data

    @cached_property
    def _members(self) -> dict[str, bytes]:
        """Returns the members of the ar archive: debian-binary, control.tar.*, data.tar.*. Raises DebError
        if the data is not an ar archive or a header has a wrong form, and what _data raises."""
        data = self._data
        if not data.startswith(b"!<arch>\n"):
            raise DebError(f"{self.source}: not a .deb file (no ar header)")
        members: dict[str, bytes] = {}
        pos = 8
        while pos + 60 <= len(data):
            try:
                name = data[pos : pos + 16].decode().strip().rstrip("/")
                size = int(data[pos + 48 : pos + 58].decode().strip())
            except ValueError as e:  # also UnicodeDecodeError
                raise DebError(f"{self.source}: an ar header of a wrong form at {pos}: {e}") from e
            members[name] = data[pos + 60 : pos + 60 + size]
            pos += 60 + size + size % 2  # each member starts at an even offset
        return members

    def _tar(self, prefix: str) -> tarfile.TarFile:
        """Returns the open tar of the first member whose name starts with prefix. Raises DebError if the
        package has no such member, the member is zstd and Python is older than 3.14, or the tar cannot be
        opened; and what _members raises."""
        for name, data in self._members.items():
            if name.startswith(prefix):
                try:
                    return tarfile.open(fileobj=io.BytesIO(_decompress(self.source, name, data)))
                except TAR_ERRORS as e:
                    raise DebError(f"{self.source}: {name}: {e}") from e
        raise DebError(f"{self.source}: the package has no {prefix}*")

    @cached_property
    def _files(self) -> dict[str, tarfile.TarInfo]:
        """Returns the members of data.tar by their absolute path. Raises DebError if data.tar cannot be
        read, and what _tar raises."""
        with self._tar("data.tar") as tar:
            try:
                return {_path(m.name): m for m in tar.getmembers()}
            except TAR_ERRORS as e:
                raise DebError(f"{self.source}: data.tar: {e}") from e

    @cached_property
    def control(self) -> dict[str, str]:
        """The fields of the control file: Package, Version, Architecture, Depends, ... It is a property:
        the first read gets the package. The value is kept after the first success.

        Returns:
            The fields, by name. A control file with no fields gives {}.

        Raises:
            NotFound: the file or the URL of the package does not exist. The package is the object of the
                call, so this is NotFound also for a question.
            DebError: the package cannot be read: the server refuses the URL (.code), the sha256 is not
                correct, the data is not a .deb file, or the package has no control file.
            Unreachable: the server does not answer.
            WaitTimeout: the server does not answer in time."""
        with self._tar("control.tar") as tar:
            try:
                member = next((m for m in tar.getmembers() if _path(m.name) == "/control"), None)
                f = tar.extractfile(member) if member else None
                if f is None:
                    raise DebError(f"{self.source}: the package has no control file")
                return _fields(f.read().decode(errors="replace"))
            except TAR_ERRORS as e:
                raise DebError(f"{self.source}: control.tar: {e}") from e

    def files(self) -> list[str]:
        """The paths of the files in the package (no directories), sorted.

        Returns:
            The paths. The list is empty if the package has no files.

        Raises:
            NotFound: the file or the URL of the package does not exist. The package is the object of the
                call, so this is NotFound also for a question.
            DebError: the package cannot be read: the server refuses the URL (.code), the sha256 is not
                correct, or the data is not a .deb file.
            Unreachable: the server does not answer.
            WaitTimeout: the server does not answer in time."""
        return sorted(p for p, m in self._files.items() if not m.isdir())

    def file(self, path: str) -> bytes | None:
        """The content of a file in the package. A link inside the package gives the file that it points to.

        Returns:
            The content, or None if the package exists but has no regular file at the path: no member, a
            directory, a link to a path that does not exist, or more than 16 links in a row.

        Raises:
            NotFound: the file or the URL of the package does not exist. The package is the object of the
                call, so this is NotFound also for a question.
            DebError: the package cannot be read: the server refuses the URL (.code), the sha256 is not
                correct, or the data is not a .deb file.
            Unreachable: the server does not answer.
            WaitTimeout: the server does not answer in time."""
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
            try:
                f = tar.extractfile(member.name)
                return f.read() if f else None
            except TAR_ERRORS as e:
                raise DebError(f"{self.source}: data.tar: {e}") from e

    def extract(self, path: str, dest: str) -> None:
        """Write a file of the package to dest, with the mode of the file.

        Raises:
            NotFound: the file or the URL of the package does not exist, or the package has no regular
                file at the path (as file() gives None).
            DebError: the package cannot be read: the server refuses the URL (.code), the sha256 is not
                correct, or the data is not a .deb file.
            Unreachable: the server does not answer.
            WaitTimeout: the server does not answer in time.
            Error: dest cannot be written."""
        data = self.file(path)
        if data is None:
            raise NotFound(f"{self.source}: the package has no file {path}")
        try:
            with open(dest, "wb") as f:
                f.write(data)
            os.chmod(dest, self._files[_path(path)].mode & 0o7777 or 0o644)
        except OSError as e:
            raise Error(f"{self.source}: write {path} to {dest}: {e}") from e


class Repository:
    """An apt repository. Flat: Repository(url). With a suite: Repository(url, "bookworm", "main")."""

    def __init__(self, url: str, suite: str = "/", component: str = "main", timeout: float = 120) -> None:
        """Keep the settings. timeout: the seconds for one download. The constructor reads nothing. Raises
        nothing."""
        self.url = url.rstrip("/") + "/"
        self.suite = suite
        self.component = component
        self.timeout = timeout
        self._index: dict[str, list[dict[str, str]]] = {}

    def _entries(self, arch: str) -> list[dict[str, str]]:
        """Returns the entries of the Packages index for the architecture. The index is read one time and
        kept. Raises what _read_index raises: NotFound, DebError, Unreachable or WaitTimeout."""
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
            NotFound: the repository has no Packages index (404 for Packages.xz, Packages.gz and Packages).
            DebError: the server refuses the index (.code), the index cannot be decompressed, or a version
                in the index has a wrong form.
            Unreachable: the server does not answer.
            WaitTimeout: the server does not answer in time."""
        found = {e.get("Version", "") for e in self._entries(arch) if _matches(e, name, arch)} - {""}
        try:
            return sorted(found, key=Version, reverse=True)
        except InvalidValue as e:  # the data of the server, not a value of the caller
            raise DebError(f"{self.url}: {name}: the index has a version of a wrong form: {e}") from e

    def package(self, name: str, version: str = "", arch: str = "amd64") -> Package | None:
        """The package with this name, version and architecture. Without a version: the newest version.
        Nothing is downloaded until a method of the Package needs the data.

        Returns:
            The Package, or None if the repository does not have the name, the version or the
            architecture.

        Raises:
            NotFound: the repository has no Packages index (404 for Packages.xz, Packages.gz and Packages).
            DebError: the server refuses the index (.code), the index cannot be decompressed, or a version
                in the index has a wrong form.
            Unreachable: the server does not answer.
            WaitTimeout: the server does not answer in time."""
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
    has its config files (rc) is not installed.

    Returns:
        The installed packages. A line that does not have 4 fields is left out. Empty text gives [].

    Raises:
        Nothing."""
    found = []
    for line in text.splitlines():
        fields = line.split("\t")
        if len(fields) == 4 and fields[3][1:2] == "i":
            raw = dict(zip(("Package", "Version", "Architecture", "db:Status-Abbrev"), fields))
            found.append(InstalledPackage(fields[0], fields[1], fields[2], fields[3][:1] == "h", raw=raw))
    return found


def _matches(entry: dict[str, str], name: str, arch: str) -> bool:
    """Returns True if the index entry is the package for the architecture (or "all") and has a
    Filename. Raises nothing."""
    return entry.get("Package") == name and entry.get("Architecture") in (arch, "all") and "Filename" in entry


def _read_index(base: str, timeout: float) -> str:
    """Returns the text of the Packages index at base: the first form that the server has. Raises
    NotFound if the server has none; DebError if the server refuses an index (not 404) or it cannot be
    decompressed; Unreachable or WaitTimeout if the server does not answer."""
    for name, decompress in _INDEXES:
        try:
            data = _get(base + name, timeout)
        except NotFound:
            continue
        try:
            return decompress(data).decode(errors="replace")
        except (OSError, EOFError, lzma.LZMAError) as e:  # gzip raises BadGzipFile, an OSError
            raise DebError(f"{base}{name}: {e}") from e
    raise NotFound(f"{base}: no Packages index ({', '.join(n for n, _ in _INDEXES)})")


def _get(url: str, timeout: float) -> bytes:
    """Returns the body of the URL. Raises NotFound for 404; DebError for another refusal (.code) or a
    broken answer; Unreachable or WaitTimeout (from no_answer) if the server does not answer."""
    try:
        with urllib.request.urlopen(urllib.request.Request(url), timeout=timeout) as res:
            return bytes(res.read())
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise NotFound(f"GET {url}: {e.code} {e.reason}") from e
        raise DebError(f"GET {url}: {e.code} {e.reason}", e.code) from e
    except http.client.HTTPException as e:
        raise DebError(f"GET {url}: the answer broke: {e}") from e
    except (urllib.error.URLError, OSError) as e:
        raise no_answer(f"GET {url}", e, timeout) from e


def _decompress(source: str, name: str, data: bytes) -> bytes:
    """Returns the data of a .zst member decompressed, and each other member as it is. Raises DebError if
    the member is zstd and Python is older than 3.14, or if the zstd data has a wrong form (ZstdError)."""
    if name.endswith(".zst"):
        try:
            zstd = importlib.import_module("compression.zstd")  # Python 3.14 and later
        except ImportError as e:
            raise DebError(f"{source}: {name} is zstd; Python 3.14 or later reads zstd") from e
        zstd_error = getattr(zstd, "ZstdError", ValueError)  # the module tells its error class
        try:
            return bytes(zstd.decompress(data))
        except zstd_error as e:
            raise DebError(f"{source}: {name}: the zstd data has a wrong form: {e}") from e
    return data  # tarfile reads gz, xz, bz2 and plain tar itself


def _path(name: str) -> str:
    """Returns the absolute path of a member name: ./opt/cni/bin/x -> /opt/cni/bin/x. Raises nothing."""
    return posixpath.normpath("/" + name.lstrip("./")) if name not in (".", "./") else "/"


def _fields(text: str) -> dict[str, str]:
    """Returns the fields of a control block. A continuation line starts with a space. A line with no
    ":" is left out. Raises nothing."""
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
        """Parse the version. Each text that has a numeric epoch (or no epoch) is a version. Raises
        InvalidValue if the epoch (before the first ":") is not a number."""
        self.text = version
        epoch, _, rest = version.partition(":") if ":" in version else ("0", "", version)
        upstream, _, revision = rest.rpartition("-") if "-" in rest else (rest, "", "0")
        if not (epoch or "0").isdigit():
            raise InvalidValue(f"not a Debian version: {version!r}: the epoch is not a number")
        self._parts = (int(epoch or 0), _split(upstream), _split(revision))

    def __lt__(self, other: "Version | str") -> bool:
        """Returns True if this version is lower than other. Raises InvalidValue if other is a str with
        an epoch that is not a number."""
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

    def packages(self, pattern: str = "*") -> "list[InstalledPackage]":
        """The packages that dpkg has installed on the node, whose names match the glob pattern (as
        dpkg-query -W takes it, for example "kube*"). Needs no sudo.

        Returns:
            The installed packages. The list is empty if none match (dpkg-query exits 1).

        Raises:
            InvalidValue: the pattern is not a package name or glob.
            CommandFailed: dpkg-query exits with a code other than 0 and 1, for example if the node has no
                dpkg.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time."""
        cmd = ["dpkg-query", "-W", "-f", DPKG_FORMAT, "--", _values.package_pattern(pattern)]
        res = self._node.run(cmd, check=False)
        if res.rc not in (0, 1):  # 1: no package matches the pattern
            raise CommandFailed(self._node.name, shlex.join(cmd), res)
        return parse_installed(res.stdout)

    def package(self, name: str) -> "InstalledPackage | None":
        """The installed package with this name (or name:arch).

        Returns:
            The InstalledPackage, or None if it is not installed. A package that is removed but has its
            config files (rc) is not installed.

        Raises:
            InvalidValue: name is not a package name.
            CommandFailed: dpkg-query exits with a code other than 0 and 1, for example if the node has no
                dpkg.
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time."""
        found = self.packages(_values.package_name(name))
        return next((p for p in found if name in (p.name, f"{p.name}:{p.arch}")), None)

    def package_of(self, path: str) -> str | None:
        """The name of the installed package that has the file at path. dpkg knows the path as the package
        lists it: with a merged /usr, ask for /usr/bin/x, not /bin/x.

        Returns:
            The package name (the first one if more packages list the file), or None if no package has
            the file. A diversion line does not count.

        Raises:
            CommandFailed: dpkg-query exits with a code other than 0 and 1 ("no package").
            Unreachable: SSH does not reach the node.
            WaitTimeout: the command does not end in time."""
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
            The paths, or None if the package is not installed (dpkg-query exits 1).

        Raises:
            InvalidValue: name is not a package name.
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
