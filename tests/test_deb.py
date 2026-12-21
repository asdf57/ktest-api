"""Tests for ktest_api.deb: .deb files built here, and repositories on a local HTTP server."""

import functools
import gzip
import hashlib
import http.server
import io
import lzma
import os
import pathlib
import sys
import tarfile
import tempfile
import threading
import types
import unittest
from typing import Literal, override
from unittest import mock

from ktest_api.deb import Package, Repository, Version, parse_installed
from ktest_api.errors import DebError, JSONError, NotFound


def tar(files: dict[str, bytes], mode: Literal["w:gz", "w:xz"], links: dict[str, str] | None = None) -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode=mode) as t:
        for name, data in files.items():
            info = tarfile.TarInfo("./" + name.lstrip("/"))
            info.size, info.mode = len(data), 0o755
            t.addfile(info, io.BytesIO(data))
        for name, target in (links or {}).items():
            info = tarfile.TarInfo("./" + name.lstrip("/"))
            info.type, info.linkname = tarfile.SYMTYPE, target
            t.addfile(info)
    return out.getvalue()


def deb(
    version: str, files: dict[str, bytes], data_name: str = "data.tar.xz", links: dict[str, str] | None = None
) -> bytes:
    """A .deb file: an ar archive with debian-binary, control.tar.gz and the data tar."""
    control = f"Package: cni\nVersion: {version}\nArchitecture: amd64\nDescription: a test\n more text\n"
    links = links if links is not None else {"/opt/cni/bin/latest": "portmap"}
    data = tar(files, "w:xz", links) if data_name.endswith(".xz") else b"x"
    members = [("debian-binary", b"2.0\n"), ("control.tar.gz", tar({"control": control.encode()}, "w:gz"))]
    members.append((data_name, data))
    out = b"!<arch>\n"
    for name, body in members:
        out += f"{name:<16}{0:<12}{0:<6}{0:<6}{100644:<8}{len(body):<10}`\n".encode() + body
        out += b"\n" if len(body) % 2 else b""
    return out


def index_entry(name: str, version: str, filename: str, data: bytes) -> str:
    sha = hashlib.sha256(data).hexdigest()
    return f"Package: {name}\nVersion: {version}\nArchitecture: amd64\nFilename: {filename}\nSHA256: {sha}\n"


def write_release(directory: pathlib.Path, paths: list[str], name: str = "InRelease") -> None:
    """Writes a Release file with the SHA256 list of the files at the paths. InRelease has the PGP armor
    of a clearsigned file, with a signature that is not real."""
    lines = [f" {hashlib.sha256((directory / p).read_bytes()).hexdigest()} 1 {p}" for p in paths]
    text = "Origin: test\nSHA256:\n" + "\n".join(lines) + "\n"
    if name == "InRelease":
        text = f"-----BEGIN PGP SIGNED MESSAGE-----\nHash: SHA256\n\n{text}-----BEGIN PGP SIGNATURE-----\n\nabc\n"
        text += "-----END PGP SIGNATURE-----\n"
    (directory / name).write_text(text)


class _Quiet(http.server.SimpleHTTPRequestHandler):
    @override
    def log_message(self, format: str, *args: object) -> None:
        pass


class RepositoryTest(unittest.TestCase):
    @override
    def setUp(self) -> None:
        self.root = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(_Quiet, directory=self.root))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.url = f"http://127.0.0.1:{server.server_address[1]}/"
        # A flat repository with only Packages.gz (as pkgs.k8s.io: Packages.xz is not there).
        # A Packages.xz that the Release file does not list is not used.
        self.debs = {v: deb(v, {"/opt/cni/bin/portmap": f"portmap {v}".encode()}) for v in ("1.2.0-1", "1.10.0~rc1-1")}
        entries = []
        for v, data in self.debs.items():
            (self.root / f"cni_{v}.deb").write_bytes(data)
            entries.append(index_entry("cni", v, f"cni_{v}.deb", data))
        (self.root / "Packages.gz").write_bytes(gzip.compress("\n".join(entries).encode()))
        (self.root / "Packages.xz").write_bytes(b"not an index")
        write_release(self.root, ["Packages.gz"])

    def test_versions_are_newest_first_and_the_default_is_the_newest(self) -> None:
        repo = Repository(self.url)
        self.assertEqual(repo.versions("cni"), ["1.10.0~rc1-1", "1.2.0-1"])
        pkg = repo.package("cni")
        assert pkg is not None
        self.assertEqual(pkg.control["Version"], "1.10.0~rc1-1")
        self.assertEqual(pkg.control["Description"], "a test\nmore text")

    def test_a_version_and_its_files(self) -> None:
        pkg = Repository(self.url).package("cni", version="1.2.0-1")
        assert pkg is not None
        self.assertEqual(pkg.files(), ["/opt/cni/bin/latest", "/opt/cni/bin/portmap"])
        self.assertEqual(pkg.file("/opt/cni/bin/portmap"), b"portmap 1.2.0-1")
        self.assertEqual(pkg.file("opt/cni/bin/latest"), b"portmap 1.2.0-1")  # a link gives its target
        self.assertIsNone(pkg.file("/opt/cni/bin/flannel"))
        dest = self.root / "out"
        pkg.extract("/opt/cni/bin/portmap", str(dest))
        self.assertEqual((dest.read_bytes(), os.stat(dest).st_mode & 0o777), (b"portmap 1.2.0-1", 0o755))
        with self.assertRaisesRegex(NotFound, "has no file /opt/cni/bin/flannel"):
            pkg.extract("/opt/cni/bin/flannel", str(dest))

    def test_a_missing_package_or_version_is_none(self) -> None:
        repo = Repository(self.url)
        self.assertIsNone(repo.package("kubelet"))
        self.assertIsNone(repo.package("cni", version="9.9.9-1"))
        self.assertEqual(repo.versions("kubelet"), [])

    def test_a_repository_with_a_suite_and_xz(self) -> None:
        base = self.root / "dists" / "stable" / "main" / "binary-amd64"
        base.mkdir(parents=True)
        entry = index_entry("cni", "1.2.0-1", "cni_1.2.0-1.deb", self.debs["1.2.0-1"])
        (base / "Packages.xz").write_bytes(lzma.compress(entry.encode()))
        (base / "Packages").write_text("not the index that apt selects")
        paths = ["main/binary-amd64/Packages", "main/binary-amd64/Packages.xz"]
        write_release(self.root / "dists" / "stable", paths, name="Release")  # no InRelease
        pkg = Repository(self.url, "stable", "main").package("cni")
        assert pkg is not None
        self.assertEqual(pkg.file("/opt/cni/bin/portmap"), b"portmap 1.2.0-1")
        with self.assertRaisesRegex(NotFound, r"lists no Packages index \(main/binary-arm64/"):
            Repository(self.url, "stable", "main").versions("cni", arch="arm64")

    def test_a_wrong_sha256_is_an_error(self) -> None:
        (self.root / "cni_1.2.0-1.deb").write_bytes(self.debs["1.10.0~rc1-1"])  # another file, the same name
        pkg = Repository(self.url).package("cni", version="1.2.0-1")
        assert pkg is not None
        with self.assertRaisesRegex(DebError, "the sha256 is not"):
            pkg.files()

    def test_a_wrong_sha256_of_the_index_is_an_error(self) -> None:
        (self.root / "Packages.gz").write_bytes(gzip.compress(b"Package: other\n"))
        with self.assertRaisesRegex(DebError, r"Packages.gz: the sha256 is not \w+ \(the sha256 of .*InRelease\)"):
            Repository(self.url).versions("cni")

    def test_a_listed_index_that_is_not_there_is_an_error(self) -> None:
        (self.root / "Packages.gz").unlink()
        with self.assertRaisesRegex(DebError, "InRelease lists the index, but the server gives 404"):
            Repository(self.url).versions("cni")

    def test_a_release_file_without_sha256_is_an_error(self) -> None:
        (self.root / "InRelease").write_text("Origin: test\n")
        with self.assertRaisesRegex(DebError, "InRelease: the Release file has no SHA256 list"):
            Repository(self.url).versions("cni")

    def test_an_entry_with_no_sha256_is_an_error(self) -> None:
        # 2h: the old package() gave a Package with no check of its data.
        entry = "Package: cni\nVersion: 1.2.0-1\nArchitecture: amd64\nFilename: cni_1.2.0-1.deb\n"
        (self.root / "Packages.gz").write_bytes(gzip.compress(entry.encode()))
        write_release(self.root, ["Packages.gz"])
        with self.assertRaisesRegex(DebError, "the index gives no SHA256"):
            Repository(self.url).package("cni")

    def test_no_release_file_tells_the_cause(self) -> None:
        with self.assertRaisesRegex(NotFound, r"nothing/: no Release file \(InRelease, Release\)"):
            Repository(self.url + "nothing/").versions("cni")


class PackageTest(unittest.TestCase):
    def test_a_file_that_is_not_a_deb(self) -> None:
        with tempfile.NamedTemporaryFile(suffix=".deb") as f:
            f.write(b"hello")
            f.flush()
            with self.assertRaisesRegex(DebError, "not a .deb file"):
                Package(f.name).files()

    @unittest.skipIf(sys.version_info >= (3, 14), "Python 3.14 reads zstd")
    def test_zstd_needs_python_3_14(self) -> None:
        with tempfile.NamedTemporaryFile(suffix=".deb") as f:
            f.write(deb("1.0-1", {}, data_name="data.tar.zst"))
            f.flush()
            with self.assertRaisesRegex(DebError, "zstd; Python 3.14 or later reads zstd"):
                Package(f.name).files()

    def test_corrupt_zstd_data_raises_deb_error(self) -> None:
        zstd = types.SimpleNamespace(ZstdError=_ZstdError, decompress=_broken_zstd)  # compression.zstd of 3.14
        with tempfile.NamedTemporaryFile(suffix=".deb") as f:
            f.write(deb("1.0-1", {}, data_name="data.tar.zst"))
            f.flush()
            with mock.patch("ktest_api.deb.importlib.import_module", return_value=zstd):
                with self.assertRaisesRegex(DebError, "the zstd data has a wrong form") as caught:
                    Package(f.name).files()
            self.assertIsInstance(caught.exception.__cause__, _ZstdError)

    @unittest.skipIf(sys.version_info < (3, 14), "Python 3.14 reads zstd")
    def test_corrupt_zstd_data_raises_deb_error_with_the_real_module(self) -> None:
        with tempfile.NamedTemporaryFile(suffix=".deb") as f:
            f.write(deb("1.0-1", {}, data_name="data.tar.zst"))
            f.flush()
            with self.assertRaisesRegex(DebError, "the zstd data has a wrong form"):
                Package(f.name).files()

    def test_more_than_16_links_is_none(self) -> None:
        with tempfile.NamedTemporaryFile(suffix=".deb") as f:
            f.write(deb("1.0-1", {}, links={"/opt/a": "b", "/opt/b": "a"}))
            f.flush()
            self.assertIsNone(Package(f.name).file("/opt/a"))


class _ZstdError(Exception):
    """The error class of a fake zstd module."""


def _broken_zstd(_data: bytes) -> bytes:
    raise _ZstdError("Unknown frame descriptor")


class VersionTest(unittest.TestCase):
    def test_the_order_of_dpkg(self) -> None:
        ordered = ["1.0~rc1-1", "1.0-1", "1.0-1.1", "1.0a-1", "1.0.1-1", "1.2-1", "1.10-1", "1:0.1-1"]
        self.assertEqual(sorted(reversed(ordered), key=Version), ordered)
        self.assertGreaterEqual(Version("1.5.1-1.1"), "1.5")
        self.assertEqual(Version("1.0"), Version("0:1.0"))  # the epoch 0 is the default
        self.assertLess(Version("1:2.0:3-1"), "1:2.0:4-1")  # a colon after the epoch is part of the version


class InstalledTest(unittest.TestCase):
    def test_installed_and_held_packages(self) -> None:
        text = (
            "kubelet\t1.31.4-1.1\tamd64\thi \n"
            "kubernetes-cni\t1.5.1-1.1\tamd64\tii \n"
            "libc6\t2.41-12\tamd64\tii \n"
            "old-tool\t0.1-1\tamd64\trc \n"  # removed; only its config files are there
        )
        found = [(p.name, p.version, p.held) for p in parse_installed(text)]
        self.assertEqual(
            found,
            [("kubelet", "1.31.4-1.1", True), ("kubernetes-cni", "1.5.1-1.1", False), ("libc6", "2.41-12", False)],
        )

    def test_a_line_of_a_wrong_form_is_an_error(self) -> None:
        # 2d: the old parser skipped the line, so a garbage output gave [] (no package).
        for text in ("broken\n", "garbage", "kubelet\t1.0\tamd64\t\n"):
            with self.subTest(text=text), self.assertRaises(JSONError):
                parse_installed(text)
        self.assertEqual(parse_installed(""), [])


if __name__ == "__main__":
    unittest.main()
