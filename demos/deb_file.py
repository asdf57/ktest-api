"""Get a binary from a Debian package without apt, run it, and show its version. The demo needs no
platform. It needs only Python and network access to the repository.

    python demos/deb_file.py

The binary is the portmap plugin of kubernetes-cni from pkgs.k8s.io. A CNI plugin shows its version
and stops when it runs with no arguments. Note: kubernetes-cni 1.2 and later has no flannel plugin.
The flannel plugin comes from its image (demos/image_file.py).
"""

import logging
import subprocess
import tempfile

from ktest_api.deb import Repository

REPOSITORY = "https://pkgs.k8s.io/core:/stable:/v1.31/deb/"
PACKAGE = "kubernetes-cni"
VERSION = ""  # "": the newest version
ARCH = "amd64"
PATH = "/opt/cni/bin/portmap"  # the path of the binary in the package

log = logging.getLogger("deb_file")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # httpx logs each request at INFO
    repo = Repository(REPOSITORY)
    log.info("%s versions: %s", PACKAGE, ", ".join(repo.versions(PACKAGE, ARCH)) or "none")
    pkg = repo.package(PACKAGE, version=VERSION, arch=ARCH)
    if pkg is None:
        raise SystemExit(f"{REPOSITORY}: no {PACKAGE} {VERSION} for {ARCH}")
    log.info("%s: %d files", pkg.source, len(pkg.files()))
    with tempfile.TemporaryDirectory() as d:
        binary = f"{d}/{PATH.rsplit('/', 1)[-1]}"
        pkg.extract(PATH, binary)
        res = subprocess.run([binary], capture_output=True, text=True, timeout=10, check=False)
        log.info("%s", (res.stdout + res.stderr).strip().splitlines()[0])


if __name__ == "__main__":
    main()
