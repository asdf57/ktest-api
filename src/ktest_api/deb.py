"""Files from Debian packages (.deb), without apt or dpkg. The code needs only Python, httpx and
python-debian, so it also works in a small container (for example Alpine with python3).

    from ktest_api.deb import Repository

    repo = Repository("https://pkgs.k8s.io/core:/stable:/v1.31/deb/")
    pkg = repo.package("kubernetes-cni", arch="amd64")  # the newest version
    pkg.extract("/opt/cni/bin/portmap", "/tmp/portmap")

A repository is flat (as in the apt line "deb URL /") or has a suite and a component (as in
"deb URL bookworm main"). As apt does, the client reads the Release file of the repository
(InRelease, else Release) and uses the first Packages index that it lists (.xz, .gz, plain). It
checks the sha256 of the index against the Release file. It selects the package, downloads it, and
checks its sha256 against the index.

Not supported: the GPG signature of the repository (the sha256 checks only show that each file is
the file of the Release file), credentials, and zstd packages on Python older than 3.14 (Ubuntu 21.10 and
later compresses its own packages with zstd).
"""

import datetime
import functools
import gzip
import hashlib
import importlib
import io
import lzma
import os
import posixpath
import re
import shlex
import tarfile
import zlib
from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import cached_property
from typing import TYPE_CHECKING, override

from debian import arfile, deb822

from . import _http, _values
from ._stderr import path_not_there
from ._util import Duration, raw_data, seconds
from .errors import CommandFailed, DebError, Error, InvalidValue, JSONError, NotFound, Refused

if TYPE_CHECKING:
    from .node import Node

TAR_ERRORS = (tarfile.TarError, EOFError, OSError, zlib.error, lzma.LZMAError)  # a damaged archive
# The forms of the Packages index in the order of preference.
_INDEXES = (("Packages.xz", lzma.decompress), ("Packages.gz", gzip.decompress), ("Packages", bytes))


class Package:
    """One .deb package: from a file, from a URL, or from Repository.package(). A method reads the
    data only when it needs it."""

    def __init__(self, source: str, sha256: str = "", timeout: Duration = 120) -> None:
        """source: a file path or an http(s) URL. sha256: if set, the data of the package must have this
        sha256. timeout: the time for the download, a duration ("1m" or seconds). The constructor reads
        nothing. A method that reads the package raises NotFound if the file or the URL does not exist.

        Raises:
            InvalidValue: timeout is not a duration.
            TypeError: source or sha256 is not a str, or timeout is not a str or a number."""
        self.source = _values.text(source, "source")
        self.sha256 = _values.text(sha256, "sha256")  # if set, the data of the package must have this sha256
        self.timeout = seconds(timeout)

    @cached_property
    def _data(self) -> bytes:
        """Returns the bytes of the package, from the URL or the file. The value is kept after the first
        success. Raises NotFound if the file does not exist or the URL gives 404; DebError if the server
        refuses the URL, Python cannot read the file, or the sha256 is wrong; Unreachable or WaitTimeout if the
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
        try:
            return {m.name: m.read() for m in arfile.ArFile(fileobj=io.BytesIO(self._data))}
        except (arfile.ArError, OSError, ValueError) as e:  # ArMember raises OSError and ValueError
            raise DebError(f"{self.source}: not a .deb file: {e}") from e

    def _tar(self, prefix: str) -> tarfile.TarFile:
        """Returns the open tar of the first member whose name starts with prefix. Raises DebError if the
        package has no such member, the member is zstd and Python is older than 3.14, or tarfile cannot open
        the tar; and what _members raises."""
        for name, data in self._members.items():
            if name.startswith(prefix):
                try:
                    return tarfile.open(fileobj=io.BytesIO(_decompress(self.source, name, data)))
                except TAR_ERRORS as e:
                    raise DebError(f"{self.source}: {name}: {e}") from e
        raise DebError(f"{self.source}: the package has no {prefix}*")

    @cached_property
    def _files(self) -> dict[str, tarfile.TarInfo]:
        """Returns the members of data.tar by their absolute path. Raises DebError if tarfile cannot read
        data.tar, and what _tar raises."""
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
            DebError: ktest-api cannot read the package: the server refuses the URL (.code), the sha256 is
                not correct, the data is not a .deb file, the package has no control.tar or no control file,
                or control.tar is zstd and Python is older than 3.14.
            Unreachable: the server does not answer, or the connection breaks.
            WaitTimeout: the server does not answer in time."""
        with self._tar("control.tar") as tar:
            try:
                member = next((m for m in tar.getmembers() if _path(m.name) == "/control"), None)
                f = tar.extractfile(member) if member else None
                if f is None:
                    raise DebError(f"{self.source}: the package has no control file")
                return _fields(deb822.Deb822(f.read().decode(errors="replace")))
            except TAR_ERRORS as e:
                raise DebError(f"{self.source}: control.tar: {e}") from e

    def files(self) -> list[str]:
        """The paths of the files in the package (no directories), sorted.

        Returns:
            The paths. The list is empty if the package has no files.

        Raises:
            NotFound: the file or the URL of the package does not exist. The package is the object of the
                call, so this is NotFound also for a question.
            DebError: ktest-api cannot read the package: the server refuses the URL (.code), the sha256 is
                not correct, the data is not a .deb file, the package has no data.tar, or data.tar is zstd
                and Python is older than 3.14.
            Unreachable: the server does not answer, or the connection breaks.
            WaitTimeout: the server does not answer in time."""
        return sorted(p for p, m in self._files.items() if not m.isdir())

    def file(self, path: str) -> bytes | None:
        """The content of a file in the package. A link inside the package gives the file that it points to.

        Returns:
            The content, or None if the package exists but has no regular file at the path: no member, a
            directory, a link to a path that does not exist, or 16 or more links in a row.

        Raises:
            TypeError: the path is not a str. Nothing is read.
            NotFound: the file or the URL of the package does not exist. The package is the object of the
                call, so this is NotFound also for a question.
            DebError: ktest-api cannot read the package: the server refuses the URL (.code), the sha256 is
                not correct, the data is not a .deb file, the package has no data.tar, or data.tar is zstd
                and Python is older than 3.14.
            Unreachable: the server does not answer, or the connection breaks.
            WaitTimeout: the server does not answer in time."""
        path = _path(_values.text(path, "the path"))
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
        """Write a file of the package to dest, with the mode of the file. For a link, dest gets the mode of
        the link.

        Raises:
            InvalidValue: dest has a NUL or a lone surrogate. Nothing is read or written.
            TypeError: the path or dest is not a str. Nothing is read or written.
            NotFound: the file or the URL of the package does not exist, or the package has no regular
                file at the path (as file() gives None).
            DebError: ktest-api cannot read the package: the server refuses the URL (.code), the sha256 is
                not correct, the data is not a .deb file, the package has no data.tar, or data.tar is zstd
                and Python is older than 3.14.
            Unreachable: the server does not answer, or the connection breaks.
            WaitTimeout: the server does not answer in time.
            Error: Python cannot write dest."""
        _values.text(path, "the path")
        _values.plain_text(dest, "dest")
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

    def __init__(self, url: str, suite: str = "/", component: str = "main", timeout: Duration = 120) -> None:
        """Keep the settings. timeout: the time for one download, a duration ("1m" or seconds). The
        constructor reads nothing.

        Raises:
            InvalidValue: timeout is not a duration.
            TypeError: url, suite or component is not a str, or timeout is not a str or a number."""
        self.url = _values.text(url, "url").rstrip("/") + "/"
        self.suite = _values.text(suite, "suite")
        self.component = _values.text(component, "component")
        self.timeout = seconds(timeout)
        self._index: dict[str, list[dict[str, str]]] = {}

    def _entries(self, arch: str) -> list[dict[str, str]]:
        """Returns the entries of the Packages index for the architecture. The index is read one time and
        kept. Raises what _read_index raises: NotFound, DebError, Unreachable or WaitTimeout."""
        if arch not in self._index:
            base, directory = self.url, ""  # flat: the Release file and the index are at the URL
            if self.suite != "/":
                base, directory = f"{self.url}dists/{self.suite}/", f"{self.component}/binary-{arch}/"
            text = _read_index(base, directory, self.timeout)
            self._index[arch] = [_fields(p) for p in deb822.Deb822.iter_paragraphs(text, use_apt_pkg=False)]
        return self._index[arch]

    def versions(self, name: str, arch: str = "amd64") -> list[str]:
        """The versions of a package in the repository, the newest first.

        Returns:
            The versions. The list is empty if the repository does not have the package.

        Raises:
            NotFound: the repository has no Release file (404 for InRelease and Release), or the Release
                file lists no Packages index for the component and the architecture. The repository is the
                object of the call, so this is NotFound also for a question.
            DebError: one of these:
                - The server refuses the Release file or the index (.code).
                - The Release file has no SHA256 list.
                - The server gives 404 for an index that the Release file lists.
                - The sha256 of the index is wrong, or Python cannot decompress the index.
                - A version in the index has a wrong form.
            Unreachable: the server does not answer, or the connection breaks.
            WaitTimeout: the server does not answer in time.
            TypeError: name or arch is not a str. Nothing goes out."""
        _values.text(name, "name")
        _values.text(arch, "arch")
        found = {e.get("Version", "") for e in self._entries(arch) if _matches(e, name, arch)} - {""}
        try:
            return sorted(found, key=Version, reverse=True)
        except InvalidValue as e:  # the data of the server, not a value of the caller
            raise DebError(f"{self.url}: {name}: the index has a version of a wrong form: {e}") from e

    def package(self, name: str, version: str = "", arch: str = "amd64") -> Package | None:
        """The package with this name, version and architecture. Without a version: the newest version.
        The method downloads no package. A method of the Package downloads the data when it needs it.

        Returns:
            The Package, or None if the repository does not have the name, the version or the
            architecture.

        Raises:
            NotFound: the repository has no Release file (404 for InRelease and Release), or the Release
                file lists no Packages index for the component and the architecture. The repository is the
                object of the call, so this is NotFound also for a question.
            DebError: one of these:
                - The server refuses the Release file or the index (.code).
                - The Release file has no SHA256 list.
                - The server gives 404 for an index that the Release file lists.
                - The sha256 of the index is wrong, or Python cannot decompress the index.
                - A version in the index has a wrong form.
                - The entry of the package in the index has no SHA256: the data of the package cannot be
                  checked.
            Unreachable: the server does not answer, or the connection breaks.
            WaitTimeout: the server does not answer in time.
            TypeError: name, version or arch is not a str. Nothing goes out."""
        _values.text(name, "name")
        _values.text(version, "version")
        _values.text(arch, "arch")
        versions = [version] if version else self.versions(name, arch)
        for e in self._entries(arch):
            if versions and _matches(e, name, arch) and e.get("Version") == versions[0]:
                if not e.get("SHA256"):
                    raise DebError(f"{self.url}: {name} {versions[0]}: the index gives no SHA256 for the package")
                return Package(self.url + e.get("Filename", ""), sha256=e.get("SHA256", ""), timeout=self.timeout)
        return None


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


def _matches(entry: dict[str, str], name: str, arch: str) -> bool:
    """Returns True if the index entry is the package for the architecture (or "all") and has a
    Filename. Raises nothing."""
    return entry.get("Package") == name and entry.get("Architecture") in (arch, "all") and "Filename" in entry


def _read_index(base: str, directory: str, timeout: float) -> str:
    """Returns the text of the Packages index in directory (relative to base), as apt selects it: the
    first form in _INDEXES that the Release file at base lists. The sha256 of the index must be the
    sha256 in the Release file. Raises NotFound if there is no Release file or it lists no index;
    DebError if the server refuses a file (not 404), gives 404 for a listed index, the sha256 is wrong,
    or Python cannot decompress the index; Unreachable or WaitTimeout if the server does not answer."""
    release, hashes = _release(base, timeout)
    for name, decompress in _INDEXES:
        sha256 = hashes.get(directory + name)
        if sha256 is None:
            continue
        url = base + directory + name
        try:
            data = _get(url, timeout)
        except NotFound as e:
            raise DebError(f"{url}: {release} lists the index, but the server gives 404", code=404) from e
        if hashlib.sha256(data).hexdigest() != sha256:
            raise DebError(f"{url}: the sha256 is not {sha256} (the sha256 of {release})")
        try:
            return decompress(data).decode(errors="replace")
        except (OSError, EOFError, lzma.LZMAError) as e:  # gzip raises BadGzipFile, an OSError
            raise DebError(f"{url}: {e}") from e
    forms = ", ".join(directory + n for n, _ in _INDEXES)
    raise NotFound(f"{release}: the Release file lists no Packages index ({forms})")


def _release(base: str, timeout: float) -> tuple[str, dict[str, str]]:
    """Returns the URL of the Release file at base and its SHA256 list (the sha256 of each file by its
    path). apt reads InRelease first, then Release. Raises NotFound if the server has neither; DebError
    if the server refuses one (not 404) or the file has no SHA256 list; Unreachable or WaitTimeout if the
    server does not answer."""
    for name in ("InRelease", "Release"):
        try:
            data = _get(base + name, timeout)
        except NotFound:
            continue
        # deb822 removes the PGP armor of InRelease. ktest-api does not verify the signature.
        hashes = deb822.Release(data.decode(errors="replace")).get("SHA256")
        if not isinstance(hashes, list) or not hashes:
            raise DebError(f"{base}{name}: the Release file has no SHA256 list")
        return base + name, {h.get("name", ""): h.get("sha256", "") for h in hashes if isinstance(h, Mapping)}
    raise NotFound(f"{base}: no Release file (InRelease, Release)")


def _get(url: str, timeout: float) -> bytes:
    """Returns the body of the URL. Raises NotFound for 404; DebError for another refusal (.code) or an
    answer of a wrong form; Unreachable or WaitTimeout (from _http.errors) if the server does not answer
    or the connection breaks."""
    with _http.errors(f"GET {url}", DebError), _http.client(timeout) as client:
        res = client.get(url)
        if res.status_code == 404:
            raise NotFound(f"GET {url}: 404 {res.reason_phrase}")
        _http.check(res)
        return res.content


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
    return posixpath.normpath("/" + name.lstrip("/"))


def _fields(paragraph: deb822.Deb822) -> dict[str, str]:
    """Returns the fields of a deb822 paragraph as a dict. A continuation line has no leading space:
    "a test\n more text" gives "a test\nmore text". Raises nothing."""
    return {key: "\n".join(line.strip() for line in value.splitlines()) for key, value in paragraph.items()}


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
