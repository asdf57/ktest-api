"""Get a binary from a container image without Docker, run it, and show its version.

    python demos/image_file.py [IMAGE] [PATH]

The default is the Flannel CNI plugin: its init container copies /flannel to /opt/cni/bin on each
node. The binary must show its version and stop when it runs with no arguments. The demo needs
only Python and network access to the registry.
"""

import subprocess
import sys
import tempfile

from ktest_api.registry import Image


def main() -> None:
    name = sys.argv[1] if len(sys.argv) > 1 else "ghcr.io/flannel-io/flannel-cni-plugin:v1.9.1-flannel3"
    path = sys.argv[2] if len(sys.argv) > 2 else "/flannel"
    img = Image(name)
    print(f"{name} ({img.platform}): {img.digest}")
    with tempfile.TemporaryDirectory() as d:
        binary = f"{d}/{path.rsplit('/', 1)[-1]}"
        img.extract(path, binary)
        res = subprocess.run([binary], capture_output=True, text=True, timeout=10, check=False)
        print((res.stdout + res.stderr).strip().splitlines()[0])


if __name__ == "__main__":
    main()
