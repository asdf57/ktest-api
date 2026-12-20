"""Get a binary from a container image without Docker, run it, and show its version. The demo needs
no platform. It needs only Python and network access to the registry.

    python demos/image_file.py

The binary is the Flannel CNI plugin: its init container copies /flannel to /opt/cni/bin on each
node. The binary shows its version and stops when it runs with no arguments.
"""

import logging
import subprocess
import tempfile

from ktest_api.registry import Image

IMAGE = "ghcr.io/flannel-io/flannel-cni-plugin:v1.9.1-flannel3"
PATH = "/flannel"  # the path of the binary in the image

log = logging.getLogger("image_file")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # httpx logs each request at INFO
    img = Image(IMAGE)
    log.info("%s (%s): %s", IMAGE, img.platform, img.digest)
    with tempfile.TemporaryDirectory() as d:
        binary = f"{d}/{PATH.rsplit('/', 1)[-1]}"
        img.extract(PATH, binary)
        res = subprocess.run([binary], capture_output=True, text=True, timeout=10, check=False)
        log.info("%s", (res.stdout + res.stderr).strip().splitlines()[0])


if __name__ == "__main__":
    main()
