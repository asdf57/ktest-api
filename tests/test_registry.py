"""Files from images (ktest_api.registry), against a fake registry on localhost."""

import gzip
import hashlib
import http.server
import io
import json
import os
import tarfile
import tempfile
import threading
import unittest
from typing import override

from ktest_api import NotFound
from ktest_api.errors import RegistryError
from ktest_api.registry import Image, Reference

TOKEN = "anonymous-token"


def _tar(entries: list[tarfile.TarInfo | tuple[str, bytes]]) -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as tar:
        for entry in entries:
            if isinstance(entry, tarfile.TarInfo):
                tar.addfile(entry)
            else:
                info = tarfile.TarInfo(entry[0])
                info.size, info.mode = len(entry[1]), 0o755
                tar.addfile(info, io.BytesIO(entry[1]))
    return out.getvalue()


def _link(name: str, target: str, kind: bytes = tarfile.SYMTYPE) -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    info.type, info.linkname = kind, target
    return info


def _dir(name: str) -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    info.type = tarfile.DIRTYPE
    return info


def _digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


class Registry:
    """The blobs and the manifests of the fake registry, by path."""

    def __init__(self) -> None:
        self.paths: dict[str, tuple[str, bytes]] = {}
        self.auth_on_cdn: list[str] = []

    def image(self, repo: str, tag: str, layers: list[bytes], bad_layer: bool = False) -> None:
        described = []
        for data in layers:
            gz = gzip.compress(data)
            self.paths[f"/v2/{repo}/blobs/{_digest(gz)}"] = ("", gz + (b"x" if bad_layer else b""))
            described.append({"mediaType": "application/vnd.oci.image.layer.v1.tar+gzip", "digest": _digest(gz)})
        manifest = json.dumps({"mediaType": "application/vnd.oci.image.manifest.v1+json", "layers": described}).encode()
        self.paths[f"/v2/{repo}/manifests/{_digest(manifest)}"] = (
            "application/vnd.oci.image.manifest.v1+json",
            manifest,
        )
        index = json.dumps(
            {
                "mediaType": "application/vnd.oci.image.index.v1+json",
                "manifests": [
                    {"digest": _digest(b"other"), "platform": {"os": "linux", "architecture": "arm64"}},
                    {"digest": _digest(manifest), "platform": {"os": "linux", "architecture": "amd64"}},
                ],
            }
        ).encode()
        self.paths[f"/v2/{repo}/manifests/{tag}"] = ("application/vnd.oci.image.index.v1+json", index)


class _RegistryServer(http.server.ThreadingHTTPServer):
    """An HTTP server with the fake registry that its handler serves."""

    def __init__(self, registry: Registry) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.registry = registry


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        assert isinstance(self.server, _RegistryServer)
        registry = self.server.registry
        host = f"http://{self.headers['Host']}"
        if self.path.startswith("/token?"):
            return self._send(200, "application/json", json.dumps({"token": TOKEN}).encode())
        if self.path.startswith("/cdn/"):
            registry.auth_on_cdn.append(self.headers.get("Authorization", ""))
            return self._send(200, "", registry.paths[self.path[len("/cdn") :]][1])
        if self.headers.get("Authorization") != f"Bearer {TOKEN}":
            challenge = f'Bearer realm="{host}/token",service="fake,registry"'
            return self._send(401, "", b"", {"WWW-Authenticate": challenge})
        if self.path not in registry.paths:
            return self._send(404, "application/json", b'{"errors":[{"code":"MANIFEST_UNKNOWN"}]}')
        if "/blobs/" in self.path:  # the CDN is another origin: localhost, not 127.0.0.1
            cdn = f"http://localhost:{self.server.server_address[1]}/cdn{self.path}"
            return self._send(307, "", b"", {"Location": cdn})
        media, body = registry.paths[self.path]
        return self._send(200, media, body)

    def _send(self, code: int, media: str, body: bytes, headers: dict[str, str] | None = None) -> None:
        self.send_response(code)
        for key, value in {"Content-Type": media, **(headers or {})}.items():
            if value:
                self.send_header(key, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    @override
    def log_message(self, format: str, *args: object) -> None:
        pass


class RegistryTest(unittest.TestCase):
    @override
    def setUp(self) -> None:
        self.registry = Registry()
        server = _RegistryServer(self.registry)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.host = f"127.0.0.1:{server.server_address[1]}"
        lower = _tar([("bin/tool", b"lower tool"), ("etc/gone", b"x"), ("opt/hidden/f", b"x"), ("data/a", b"A")])
        upper = _tar(
            [
                ("bin/tool", b"upper tool"),
                ("etc/.wh.gone", b""),
                ("opt/hidden/.wh..wh..opq", b""),
                _link("usr/bin/tool", "../../bin/tool"),
                _link("lib", "data"),
                _link("bin/hard", "bin/tool", tarfile.LNKTYPE),
                _link("loop/a", "b"),
                _link("loop/b", "a"),
                _dir("bin"),
            ]
        )
        self.registry.image("demo/tool", "v1", [lower, upper])
        self.image = Image(f"{self.host}/demo/tool:v1")

    def test_the_top_layer_wins(self) -> None:
        self.assertEqual(self.image.file("/bin/tool"), b"upper tool")
        self.assertTrue(self.registry.auth_on_cdn)
        self.assertEqual(set(self.registry.auth_on_cdn), {""}, "the token must not go to the CDN")

    def test_whiteouts_hide_the_lower_layers(self) -> None:
        self.assertIsNone(self.image.file("/etc/gone"))
        self.assertIsNone(self.image.file("/opt/hidden/f"))

    def test_links_are_followed_inside_the_image(self) -> None:
        self.assertEqual(self.image.file("/usr/bin/tool"), b"upper tool")
        self.assertEqual(self.image.file("/bin/hard"), b"upper tool")
        self.assertEqual(self.image.file("/lib/a"), b"A")

    def test_a_directory_or_a_missing_file_is_none(self) -> None:
        self.assertIsNone(self.image.file("/bin"))
        self.assertIsNone(self.image.file("/no/such/file"))

    def test_more_than_16_links_is_none(self) -> None:
        self.assertIsNone(self.image.file("/loop/a"))
        with self.assertRaisesRegex(NotFound, "no file /loop/a"):
            self.image.extract("/loop/a", "/nonexistent/dest")

    def test_extract_writes_the_file_with_its_mode(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            dest = os.path.join(d, "tool")
            self.image.extract("bin/tool", dest)
            with open(dest, "rb") as f:
                self.assertEqual(f.read(), b"upper tool")
            self.assertEqual(os.stat(dest).st_mode & 0o777, 0o755)
            with self.assertRaisesRegex(NotFound, "no file /etc/gone"):
                self.image.extract("/etc/gone", dest)

    def test_the_platform_selects_the_manifest(self) -> None:
        self.assertTrue(self.image.digest.startswith("sha256:"))
        with self.assertRaisesRegex(RegistryError, r"no image for linux/s390x \(found: linux/arm64, linux/amd64\)"):
            _ = Image(f"{self.host}/demo/tool:v1", platform="linux/s390x").digest

    def test_a_missing_image_is_not_found(self) -> None:
        with self.assertRaisesRegex(NotFound, "MANIFEST_UNKNOWN"):
            _ = Image(f"{self.host}/demo/tool:v2").digest

    def test_a_wrong_layer_digest_is_an_error(self) -> None:
        self.registry.image("demo/bad", "v1", [_tar([("f", b"data")])], bad_layer=True)
        with self.assertRaisesRegex(RegistryError, "the layer has the digest"):
            Image(f"{self.host}/demo/bad:v1").file("/f")

    def test_a_manifest_without_layers_is_a_registry_error(self) -> None:
        for layers in (None, "x", ["x"]):
            manifest = json.dumps({"mediaType": "application/vnd.oci.image.manifest.v1+json", "layers": layers})
            if layers is None:
                manifest = json.dumps({"mediaType": "application/vnd.oci.image.manifest.v1+json"})
            body = manifest.encode()
            self.registry.paths["/v2/demo/bare/manifests/v1"] = ("application/vnd.oci.image.manifest.v1+json", body)
            image = Image(f"{self.host}/demo/bare:v1")
            with self.subTest(layers=layers), self.assertRaisesRegex(RegistryError, "no list of layers"):
                image.file("/bin/tool")  # the old code returned None: "no such file"


class ReferenceTest(unittest.TestCase):
    def test_names(self) -> None:
        cases = {
            "nginx": ("docker.io", "library/nginx", "latest"),
            "flannel/flannel:v1": ("docker.io", "flannel/flannel", "v1"),
            "ghcr.io/a/b:v1": ("ghcr.io", "a/b", "v1"),
            "localhost:5000/a@sha256:ab": ("localhost:5000", "a", "sha256:ab"),
            "registry.k8s.io/pause:3.10": ("registry.k8s.io", "pause", "3.10"),
        }
        for name, want in cases.items():
            self.assertEqual(Reference.parse(name), Reference(*want), name)


if __name__ == "__main__":
    unittest.main()
