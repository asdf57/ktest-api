"""Files from container images, without Docker. The code needs only Python and httpx, so it also works
in a small container (for example Alpine with python3).

    from ktest_api.registry import Image

    img = Image("ghcr.io/flannel-io/flannel-cni-plugin:v1.9.1-flannel3")
    img.extract("/flannel", "/tmp/flannel")

The pull is anonymous. If the registry asks for a token, the client gets a pull token from it.
It reads the layers from the top layer down, and stops at the first layer that has the file. It
obeys whiteouts and follows links inside the image. It checks the sha256 digest of each blob that
it reads.

Not supported: credentials (private images), zstd layers, and plain HTTP (except for localhost).
"""

import contextlib
import hashlib
import io
import json
import lzma
import os
import posixpath
import tarfile
import zlib
from collections.abc import Buffer, Iterator
from dataclasses import dataclass
from functools import cached_property
from typing import Any, override

import httpx

from . import _http, _values
from ._json import dig, items
from ._util import Duration, seconds
from .errors import Error, NotFound, RegistryError

DOCKER_HUB = "docker.io"
_DOCKER_HUB_API = "registry-1.docker.io"
_INDEXES = ("application/vnd.oci.image.index.v1+json", "application/vnd.docker.distribution.manifest.list.v2+json")
_MANIFESTS = ("application/vnd.oci.image.manifest.v1+json", "application/vnd.docker.distribution.manifest.v2+json")
_MAX_LINKS = 16


@dataclass(frozen=True)
class Reference:
    """A parsed image name. For example, nginx is docker.io, library/nginx, latest."""

    registry: str
    repository: str
    reference: str  # a tag or a sha256: digest

    @staticmethod
    def parse(name: str) -> "Reference":
        """Parse an image name. For example, nginx gives docker.io, library/nginx, latest.

        Returns:
            The Reference. The method does not check the name: each text gives a Reference.

        Raises:
            Nothing."""
        rest, digest = name.split("@", 1) if "@" in name else (name, "")
        first, _, after = rest.partition("/")
        if after and ("." in first or ":" in first or first == "localhost"):
            registry, rest = first, after
        else:
            registry = DOCKER_HUB
        repository, tag = rest, "latest"
        if ":" in rest.rsplit("/", 1)[-1]:
            repository, tag = rest.rsplit(":", 1)
        if registry == DOCKER_HUB and "/" not in repository:
            repository = "library/" + repository
        return Reference(registry, repository, digest or tag)


class Image:
    """An image in a registry, for one platform ("os/arch" or "os/arch/variant")."""

    def __init__(self, name: str, platform: str = "linux/amd64", timeout: Duration = 60) -> None:
        """Parse the name. timeout: the time for one request, a duration ("1m" or seconds). The constructor
        sends no request. A method that reads the image raises NotFound if the registry has no such image.

        Raises:
            InvalidValue: timeout is not a duration.
            TypeError: the name or the platform is not a str, or timeout is not a str or a number."""
        self.name = _values.text(name, "name")
        self.ref = Reference.parse(name)
        self.platform = _values.text(platform, "platform")
        self.timeout = seconds(timeout)
        host = _DOCKER_HUB_API if self.ref.registry == DOCKER_HUB else self.ref.registry
        local = host.split(":", maxsplit=1)[0] in ("localhost", "127.0.0.1")
        self._base = f"{'http' if local else 'https'}://{host}/v2/{self.ref.repository}"
        self._token = ""

    @property
    def digest(self) -> str:
        """The digest of the image manifest for the platform.

        Returns:
            The digest, for example "sha256:...". The method reads the manifest one time and keeps it.

        Raises:
            NotFound: the registry has no image with this name and tag or digest (HTTP 404 for the
                manifest). The image is the object of the call, so this is NotFound also for a question.
            RegistryError: one of these:
                - The registry refuses the image, the manifest, a layer or the token (.code).
                - The image has no manifest for the platform.
                - The data is not correct: a wrong digest, a manifest that is not a JSON object or has no
                  list of layers, or a layer that is not a tar or is zstd.
            Unreachable: the registry does not answer, or the connection breaks.
            WaitTimeout: the registry does not answer in time."""
        return self._manifest[0]

    def file(self, path: str) -> bytes | None:
        """The content of the file at the path in the image.

        Returns:
            The content, or None if the image exists but has no regular file at the path: no file, a
            directory, a device, a file that a whiteout removes, a link to a path that does not exist, or
            16 or more links in a row.

        Raises:
            NotFound: the registry has no image with this name and tag or digest (HTTP 404 for the
                manifest). The image is the object of the call, so this is NotFound also for a question.
            RegistryError: one of these:
                - The registry refuses the image, the manifest, a layer or the token (.code).
                - The image has no manifest for the platform.
                - The data is not correct: a wrong digest, a manifest that is not a JSON object or has no
                  list of layers, or a layer that is not a tar or is zstd.
            Unreachable: the registry does not answer, or the connection breaks.
            WaitTimeout: the registry does not answer in time.
            TypeError: the path is not a str. Nothing is read."""
        found = self._find(_values.text(path, "path"))
        return found[0] if found else None

    def extract(self, path: str, dest: str) -> None:
        """Write the file at the path in the image to dest, with the permission bits (0o777) of the file in
        the image.

        Raises:
            InvalidValue: dest has a NUL or a lone surrogate. Nothing is read or written.
            TypeError: the path or dest is not a str. Nothing is read or written.
            NotFound: the registry has no image with this name and tag or digest (HTTP 404 for the
                manifest), or the image has no regular file at the path (as file() gives None).
            RegistryError: one of these:
                - The registry refuses the image, the manifest, a layer or the token (.code).
                - The image has no manifest for the platform.
                - The data is not correct: a wrong digest, a manifest that is not a JSON object or has no
                  list of layers, or a layer that is not a tar or is zstd.
            Unreachable: the registry does not answer, or the connection breaks.
            WaitTimeout: the registry does not answer in time.
            Error: Python cannot write dest."""
        _values.plain_text(dest, "dest")
        found = self._find(_values.text(path, "path"))
        if found is None:
            raise NotFound(f"{self.name} ({self.platform}): no file {path}")
        data, mode = found
        try:
            with open(dest, "wb") as out:
                out.write(data)
            os.chmod(dest, mode & 0o777)
        except OSError as e:
            raise Error(f"{self.name}: write {path} to {dest}: {e}") from e

    # The manifest and the layers.

    @cached_property
    def _manifest(self) -> tuple[str, dict[str, Any]]:
        """Returns the digest and the manifest for the platform. For an index, it reads the manifest of the
        platform. The value is kept after the first success. Raises NotFound, RegistryError, Unreachable
        and WaitTimeout as _get_manifest and _select do, and RegistryError if the manifest has no list of
        layers."""
        digest, manifest = self._get_manifest(self.ref.reference)
        if manifest.get("mediaType") in _INDEXES or "manifests" in manifest:
            digest, manifest = self._get_manifest(self._select(manifest))
        layers = manifest.get("layers")
        if not isinstance(layers, list) or not all(isinstance(layer, dict) for layer in layers):
            raise RegistryError(f"{self.name}: the manifest has no list of layers: {str(layers)[:100]!r}", self.name)
        return digest, manifest

    def _get_manifest(self, reference: str) -> tuple[str, dict[str, Any]]:
        """Returns the digest and the JSON object of the manifest or index for a tag or a digest. Raises
        NotFound if the registry answers 404; RegistryError if it refuses the request, the digest is wrong,
        or the body is not a JSON object; Unreachable or WaitTimeout if the registry does not answer or the
        connection breaks."""
        try:
            res = self._open(f"{self._base}/manifests/{reference}", accept=", ".join(_INDEXES + _MANIFESTS))
        except RegistryError as e:
            if e.code == 404:
                raise NotFound(f"{self.name}: the registry has no image {reference}: {e}") from e
            raise
        with (
            contextlib.closing(res),
            _http.errors(f"{self.name}: the manifest {reference}", self._refused),
        ):
            body = res.read()
        digest = "sha256:" + hashlib.sha256(body).hexdigest()
        if reference.startswith("sha256:") and reference != digest:
            raise RegistryError(f"{self.name}: the manifest has the digest {digest}, not {reference}", self.name)
        try:
            manifest = json.loads(body)
        except ValueError as e:
            raise RegistryError(f"{self.name}: the manifest is not JSON: {e}", self.name) from e
        if not isinstance(manifest, dict):
            raise RegistryError(f"{self.name}: the manifest is not a JSON object", self.name)
        return digest, manifest

    def _select(self, index: dict[str, Any]) -> str:
        """Returns the digest of the manifest for the platform in an index. Raises RegistryError if the
        index has no manifest for the platform, or the entry has no digest."""
        want = self.platform.split("/")
        found = []
        for entry in items(index, "manifests"):
            have = [
                str(dig(entry, "platform", "os", default="")),
                str(dig(entry, "platform", "architecture", default="")),
            ]
            variant = str(dig(entry, "platform", "variant", default=""))
            if "unknown" not in have:  # an attestation, not an image
                found.append("/".join(have + ([variant] if variant else [])))
            if have == want[:2] and (len(want) < 3 or variant == want[2]):
                return _digest(self.name, entry)
        raise RegistryError(f"{self.name}: no image for {self.platform} (found: {', '.join(found)})", self.name)

    def _find(self, path: str) -> tuple[bytes, int] | None:
        """The data and the mode of the regular file at the path. It follows symbolic links and hard
        links inside the image. Returns None if the image has no regular file at the path, also after
        _MAX_LINKS or more links in a row.

        Raises NotFound, RegistryError, Unreachable or WaitTimeout as _manifest and _search do."""
        path = posixpath.normpath("/" + path).lstrip("/")
        layers = self._manifest[1].get("layers", [])
        for _ in range(_MAX_LINKS):
            found, target = None, None
            for layer in reversed(layers):
                found, target, stop = self._search(layer, path)
                if found is not None or target is not None or stop:
                    break
            if found is not None or target is None:
                return found
            path = target
        return None

    def _search(self, layer: dict[str, Any], path: str) -> tuple[tuple[bytes, int] | None, str | None, bool]:
        """Search one layer for the path. Returns (the file, the path of a link to follow, stop).
        stop is True if a whiteout in this layer hides the path in the lower layers. Raises RegistryError
        if the layer is zstd, has no digest, is not a tar, or has a wrong digest, or the registry
        refuses it; Unreachable or WaitTimeout if the registry does not answer."""
        media = str(layer.get("mediaType") or "")
        if "zstd" in media:
            raise RegistryError(
                f"{self.name}: the layer {_digest(self.name, layer)} is zstd, which is not supported", self.name
            )
        what = f"{self.name}: the layer {_digest(self.name, layer)}"
        res = self._open(f"{self._base}/blobs/{_digest(self.name, layer)}")
        with contextlib.closing(res), _http.errors(what, self._refused):
            stream = _Hashed(res.iter_bytes())
            try:
                found, target, stop = _scan(tarfile.open(fileobj=stream, mode="r|*"), path)
                stream.drain()
            except (tarfile.TarError, EOFError, zlib.error, lzma.LZMAError) as e:
                raise RegistryError(f"{what}: {e}", self.name) from e
        if stream.digest() != _digest(self.name, layer):
            raise RegistryError(
                f"{self.name}: the layer has the digest {stream.digest()}, not {_digest(self.name, layer)}", self.name
            )
        return found, target, stop

    # HTTP.

    @cached_property
    def _client(self) -> httpx.Client:
        """Returns the httpx client of this image, made at the first request. Raises nothing."""
        return _http.client(self.timeout)

    def _refused(self, message: str, code: int) -> RegistryError:
        """Returns the RegistryError for a refusal of the registry (code: the HTTP status, 0 if there is
        none). Raises nothing."""
        return RegistryError(message, self.name, code)

    def _open(self, url: str, accept: str = "") -> httpx.Response:
        """Open the URL. If the registry asks for a token, get an anonymous pull token. The token goes
        only to the registry: httpx does not send it to another host after a redirect (to a CDN).
        Returns the open response: the caller reads and closes it.

        Raises RegistryError if the registry refuses the URL (.code, also 404) or the token; Unreachable
        or WaitTimeout (from _http.errors) if the registry does not answer."""
        with _http.errors(f"{self.name}: GET {url}", self._refused):
            res = self._send(url, accept)
            challenge = res.headers.get("WWW-Authenticate", "")
            if res.status_code == 401 and challenge.lower().startswith("bearer "):
                res.close()
                self._token = self._get_token(challenge)
                res = self._send(url, accept)
            _http.check(res)
            return res

    def _send(self, url: str, accept: str) -> httpx.Response:
        """Returns the open response of a GET of the URL, with the token if there is one. Raises what httpx
        raises: the caller changes it."""
        headers = {"Accept": accept} if accept else {}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        return self._client.send(self._client.build_request("GET", url, headers=headers), stream=True)

    def _get_token(self, challenge: str) -> str:
        """Returns an anonymous pull token from the realm of the challenge. Raises RegistryError if the
        challenge has no realm, or the realm refuses the request, or its answer is not JSON or has no
        token; Unreachable or WaitTimeout (from _http.errors) if the realm does not answer."""
        params = _challenge_params(challenge[len("bearer ") :])
        realm = params.pop("realm", "")
        if not realm:
            raise RegistryError(
                f"{self.name}: the registry asks for a token, but gives no realm: {challenge}", self.name, 401
            )
        params.setdefault("scope", f"repository:{self.ref.repository}:pull")
        with _http.errors(f"{self.name}: no anonymous token from {realm}", self._refused):
            res = self._client.get(realm, params=params)
            _http.check(res)
        try:
            answer = json.loads(res.content)
        except ValueError as e:
            raise RegistryError(f"{self.name}: the answer of {realm} is not JSON: {e}", self.name) from e
        token = str(dig(answer, "token", default="") or dig(answer, "access_token", default=""))
        if not token:
            raise RegistryError(f"{self.name}: the answer of {realm} has no token", self.name)
        return token


def _scan(tar: tarfile.TarFile, path: str) -> tuple[tuple[bytes, int] | None, str | None, bool]:
    """Search the members of one layer for the path. Returns (the file, the path of a link to follow,
    stop). stop is True if a whiteout in this layer hides the path in the lower layers. It raises what
    tarfile raises for a bad tar or a broken stream (the caller changes it to a ktest-api error)."""
    found: tuple[bytes, int] | None = None
    target: str | None = None
    stop = False
    with tar:
        for member in tar:
            name = posixpath.normpath("/" + member.name).lstrip("/")
            base, leaf = posixpath.split(name)
            if leaf == ".wh..wh..opq" and (not base or path.startswith(base + "/")):
                stop = True  # an opaque directory: the lower layers do not show in it
            elif leaf.startswith(".wh.") and _covers(posixpath.join(base, leaf[4:]), path):
                stop = True
            elif member.issym() and _covers(name, path):
                link = posixpath.join(posixpath.dirname(name), member.linkname)
                resolved = posixpath.normpath("/" + link.lstrip("/")).rstrip("/")
                target = (resolved + path[len(name) :]).lstrip("/")
            elif name == path and member.islnk():
                target = posixpath.normpath("/" + member.linkname).lstrip("/")
            elif name == path and member.isfile():
                data = tar.extractfile(member)
                assert data is not None
                found = (data.read(), member.mode)
            elif name == path:
                stop = True  # a directory or a device: not a regular file
            if found is not None or target is not None:
                return found, target, True
    return found, target, stop


def _covers(name: str, path: str) -> bool:
    """Returns True if name is the path or a parent directory of the path. Raises nothing."""
    return path == name or path.startswith(name + "/")


def _challenge_params(text: str) -> dict[str, str]:
    """Returns the key="value" pairs of a WWW-Authenticate challenge. A value can contain commas. Raises
    nothing."""
    params: dict[str, str] = {}
    while text:
        key, _, text = text.strip().partition("=")
        if text.startswith('"'):
            value, _, text = text[1:].partition('"')
        else:
            value, _, text = text.partition(",")
        params[key.strip().lower()] = value
        text = text.lstrip(",")
    return params


class _Hashed(io.RawIOBase):
    """A stream over the parts of a download. It computes the sha256 digest of the bytes that it reads."""

    def __init__(self, parts: Iterator[bytes]) -> None:
        """Keep the parts (response.iter_bytes()). Raises nothing."""
        super().__init__()
        self._parts = parts
        self._rest = b""
        self._sha = hashlib.sha256()

    @override
    def readable(self) -> bool:
        """Returns True: the stream is readable. Raises nothing."""
        return True

    @override
    def readinto(self, buffer: Buffer) -> int:
        """Read into the buffer and add the bytes to the digest. Returns the count of bytes; 0 at the end.
        Raises what httpx raises while it reads: the caller changes it."""
        view = memoryview(buffer).cast("B")
        while not self._rest:
            part = next(self._parts, None)
            if part is None:
                return 0
            self._rest = part
        data, self._rest = self._rest[: len(view)], self._rest[len(view) :]
        view[: len(data)] = data
        self._sha.update(data)
        return len(data)

    def drain(self) -> None:
        """Read the rest of the stream, so that the digest covers all the blob. Raises what readinto
        raises."""
        while self.read(1 << 20):
            pass

    def digest(self) -> str:
        """Returns the sha256 digest of the bytes read until now. Raises nothing."""
        return "sha256:" + self._sha.hexdigest()


def _digest(name: str, entry: dict[str, Any]) -> str:
    """Returns the digest of a manifest entry or a layer. Raises RegistryError if it has none."""
    digest = entry.get("digest")
    if not isinstance(digest, str) or not digest:
        raise RegistryError(f"{name}: a manifest entry has no digest", name)
    return digest
