"""Files from container images, without Docker. The code uses only the Python standard library, so
it also works in a small container (for example Alpine with python3).

    from ktest_api.registry import Image

    img = Image("ghcr.io/flannel-io/flannel-cni-plugin:v1.9.1-flannel3")
    img.extract("/flannel", "/tmp/flannel")

The pull is anonymous. If the registry asks for a token, the client gets a pull token from it.
It reads the layers from the top layer down, and stops at the first layer that has the file. It
obeys whiteouts and follows links inside the image. It checks the sha256 digest of each blob that
it reads.

Not supported: credentials (private images), zstd layers, and plain HTTP (except for localhost).
"""

import hashlib
import http.client
import io
import json
import lzma
import os
import posixpath
import tarfile
import urllib.error
import urllib.parse
import urllib.request
import zlib
from dataclasses import dataclass
from collections.abc import Buffer
from functools import cached_property
from typing import Any, override

from .errors import Error, NotFound, RegistryError
from ._util import no_answer
from ._json import dig, items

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

    def __init__(self, name: str, platform: str = "linux/amd64", timeout: float = 60) -> None:
        """Parse the name. timeout: the seconds for one request. The constructor sends no request. A
        method that reads the image raises NotFound if the registry has no such image. Raises nothing."""
        self.name = name
        self.ref = Reference.parse(name)
        self.platform = platform
        self.timeout = timeout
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
            RegistryError: the registry refuses the image, the manifest, a layer or the token (.code), the
                image has no manifest for the platform, or the data is not correct (a wrong digest, a manifest
                that is not a JSON object, a layer that is not a tar or is zstd, more than 16 links).
            Unreachable: the registry does not answer.
            WaitTimeout: the registry does not answer in time."""
        return self._manifest[0]

    def file(self, path: str) -> bytes | None:
        """The content of the file at the path in the image.

        Returns:
            The content, or None if the image exists but has no regular file at the path: no file, a
            directory, a device, a file that a whiteout removes, or a link to a path that does not exist.

        Raises:
            NotFound: the registry has no image with this name and tag or digest (HTTP 404 for the
                manifest). The image is the object of the call, so this is NotFound also for a question.
            RegistryError: the registry refuses the image, the manifest, a layer or the token (.code), the
                image has no manifest for the platform, or the data is not correct (a wrong digest, a manifest
                that is not a JSON object, a layer that is not a tar or is zstd, more than 16 links).
            Unreachable: the registry does not answer.
            WaitTimeout: the registry does not answer in time."""
        found = self._find(path)
        return found[0] if found else None

    def extract(self, path: str, dest: str) -> None:
        """Write the file at the path in the image to dest, with the mode of the file in the image.

        Raises:
            NotFound: the registry has no image with this name and tag or digest (HTTP 404 for the
                manifest), or the image has no regular file at the path.
            RegistryError: the registry refuses the image, the manifest, a layer or the token (.code), the
                image has no manifest for the platform, or the data is not correct (a wrong digest, a manifest
                that is not a JSON object, a layer that is not a tar or is zstd, more than 16 links).
            Unreachable: the registry does not answer.
            WaitTimeout: the registry does not answer in time.
            Error: dest cannot be written."""
        found = self._find(path)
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
        and WaitTimeout as _get_manifest and _select do."""
        digest, manifest = self._get_manifest(self.ref.reference)
        if manifest.get("mediaType") in _INDEXES or "manifests" in manifest:
            digest, manifest = self._get_manifest(self._select(manifest))
        return digest, manifest

    def _get_manifest(self, reference: str) -> tuple[str, dict[str, Any]]:
        """Returns the digest and the JSON object of the manifest or index for a tag or a digest. Raises
        NotFound if the registry answers 404; RegistryError if it refuses the request, the answer breaks,
        the digest is wrong, or the body is not a JSON object; Unreachable or WaitTimeout if the registry
        does not answer."""
        try:
            res = self._open(f"{self._base}/manifests/{reference}", accept=", ".join(_INDEXES + _MANIFESTS))
        except RegistryError as e:
            if e.code == 404:
                raise NotFound(f"{self.name}: the registry has no image {reference}: {e}") from e
            raise
        with res:
            try:
                body = res.read()
            except http.client.HTTPException as e:
                raise RegistryError(f"{self.name}: the manifest {reference}: {e}", self.name) from e
            except OSError as e:
                raise no_answer(f"{self.name}: the manifest {reference}", e, self.timeout) from e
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
        links inside the image. Returns None if the image has no regular file at the path.

        Raises RegistryError if there are more than _MAX_LINKS links, and NotFound, RegistryError,
        Unreachable or WaitTimeout as _manifest and _search do."""
        path = posixpath.normpath("/" + path).lstrip("/")
        layers = items(self._manifest[1], "layers")
        for _ in range(_MAX_LINKS):
            found, target = None, None
            for layer in reversed(layers):
                found, target, stop = self._search(layer, path)
                if found is not None or target is not None or stop:
                    break
            if found is not None or target is None:
                return found
            path = target
        raise RegistryError(f"{self.name}: more than {_MAX_LINKS} links for {path}", self.name)

    def _search(self, layer: dict[str, Any], path: str) -> tuple[tuple[bytes, int] | None, str | None, bool]:
        """Search one layer for the path. Returns (the file, the path of a link to follow, stop).
        stop is True if a whiteout in this layer hides the path in the lower layers. Raises RegistryError
        if the layer is zstd, has no digest, is not a tar, breaks, or has a wrong digest, or the registry
        refuses it; Unreachable or WaitTimeout if the registry does not answer."""
        media = str(layer.get("mediaType") or "")
        if "zstd" in media:
            raise RegistryError(
                f"{self.name}: the layer {_digest(self.name, layer)} is zstd, which is not supported", self.name
            )
        with self._open(f"{self._base}/blobs/{_digest(self.name, layer)}") as res:
            stream = _Hashed(res)
            try:
                found, target, stop = _scan(tarfile.open(fileobj=stream, mode="r|*"), path)
                stream.drain()
            except (tarfile.TarError, EOFError, zlib.error, lzma.LZMAError, http.client.HTTPException) as e:
                raise RegistryError(f"{self.name}: the layer {_digest(self.name, layer)}: {e}", self.name) from e
            except OSError as e:
                raise no_answer(f"{self.name}: the layer {_digest(self.name, layer)}", e, self.timeout) from e
        if stream.digest() != _digest(self.name, layer):
            raise RegistryError(
                f"{self.name}: the layer has the digest {stream.digest()}, not {_digest(self.name, layer)}", self.name
            )
        return found, target, stop

    # HTTP.

    def _open(self, url: str, accept: str = "") -> http.client.HTTPResponse:
        """Open the URL. If the registry asks for a token, get an anonymous pull token. The token goes
        only to the registry. A redirect (to a CDN) does not get it. Returns the open response.

        Raises RegistryError if the registry refuses the URL (.code, also 404) or the token; Unreachable
        or WaitTimeout (from no_answer) if the registry does not answer."""
        for attempt in range(2):
            req = urllib.request.Request(url)
            if accept:
                req.add_header("Accept", accept)
            if self._token:
                req.add_unredirected_header("Authorization", f"Bearer {self._token}")
            try:
                res = urllib.request.urlopen(req, timeout=self.timeout)
                assert isinstance(res, http.client.HTTPResponse)
                return res
            except urllib.error.HTTPError as e:
                challenge = e.headers.get("WWW-Authenticate", "")
                if e.code == 401 and attempt == 0 and challenge.lower().startswith("bearer "):
                    self._token = self._get_token(challenge)
                    continue
                body = e.read(300).decode(errors="replace").strip()
                raise RegistryError(
                    f"{self.name}: GET {url}: {e.code} {e.reason}: {body or 'no message'}", self.name, e.code
                ) from e
            except (urllib.error.URLError, OSError) as e:
                raise no_answer(f"{self.name}: GET {url}", e, self.timeout) from e
        raise RegistryError(f"{self.name}: GET {url}: the registry refuses the anonymous token", self.name, 401)

    def _get_token(self, challenge: str) -> str:
        """Returns an anonymous pull token from the realm of the challenge. Raises RegistryError if the
        challenge has no realm, or the realm refuses the request, or its answer is not JSON or has no
        token; Unreachable or WaitTimeout (from no_answer) if the realm does not answer."""
        params = _challenge_params(challenge[len("bearer ") :])
        realm = params.pop("realm", "")
        if not realm:
            raise RegistryError(
                f"{self.name}: the registry asks for a token, but gives no realm: {challenge}", self.name, 401
            )
        params.setdefault("scope", f"repository:{self.ref.repository}:pull")
        url = realm + ("&" if "?" in realm else "?") + urllib.parse.urlencode(params)
        try:
            with urllib.request.urlopen(url, timeout=self.timeout) as res:
                answer = json.loads(res.read())
        except urllib.error.HTTPError as e:
            raise RegistryError(f"{self.name}: no anonymous token from {realm}: {e}", self.name, e.code) from e
        except (urllib.error.URLError, OSError) as e:
            raise no_answer(f"{self.name}: GET {realm}", e, self.timeout) from e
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
                target = posixpath.normpath("/" + link).lstrip("/") + path[len(name) :]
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
    """A stream that computes the sha256 digest of the bytes that it reads."""

    def __init__(self, raw: http.client.HTTPResponse) -> None:
        """Wrap the response. Raises nothing."""
        super().__init__()
        self._raw = raw
        self._sha = hashlib.sha256()

    @override
    def readable(self) -> bool:
        """Returns True: the stream is readable. Raises nothing."""
        return True

    @override
    def readinto(self, buffer: Buffer) -> int:
        """Read into the buffer and add the bytes to the digest. Returns the count of bytes; 0 at the end.
        Raises what the response raises (OSError, http.client.HTTPException): the caller changes it."""
        view = memoryview(buffer).cast("B")
        data = self._raw.read(len(view))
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
