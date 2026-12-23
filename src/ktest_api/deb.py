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

import gzip
import hashlib
import importlib
import io
import lzma
import os
import posixpath
import re
import tarfile
import zlib
from collections.abc import Mapping
from functools import cached_property

from debian import arfile, deb822

from . import _http, _values
from ._util import Duration, seconds
from .dpkg import (
    APT_ACTIONS,
    APT_HISTORY,
    DPKG_FORMAT,
    AptChange,
    AptEvent,
    Dpkg,
    InstalledPackage,
    Version,
    parse_apt_history,
    parse_installed,
)
from .errors import DebError, Error, InvalidValue, NotFound

__all__ = [
    "APT_ACTIONS",
    "APT_HISTORY",
    "DPKG_FORMAT",
    "AptChange",
    "AptEvent",
    "Dpkg",
    "InstalledPackage",
    "Package",
    "Repository",
    "Version",
    "parse_apt_history",
    "parse_installed",
]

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
