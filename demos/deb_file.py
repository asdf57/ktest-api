"""Get a binary from a Debian package without apt, run it, and show its version.

    python demos/deb_file.py [REPOSITORY] [PACKAGE] [PATH] [--version V]

The default is the portmap plugin of kubernetes-cni from pkgs.k8s.io. A CNI plugin shows its version
and stops when it runs with no arguments. Note: kubernetes-cni 1.2 and later has no flannel plugin;
the flannel plugin comes from its image (demos/image_file.py). The demo needs only Python and
network access to the repository.
"""

import argparse
import subprocess
import tempfile

from ktest_api.deb import Repository


def main() -> None:
    parser = argparse.ArgumentParser(description="Get a binary from a Debian package, and run it. No session.")
    parser.add_argument("repository", nargs="?", default="https://pkgs.k8s.io/core:/stable:/v1.31/deb/")
    parser.add_argument("package", nargs="?", default="kubernetes-cni")
    parser.add_argument("path", nargs="?", default="/opt/cni/bin/portmap", help="the path of the binary")
    parser.add_argument("--version", default="", help="the package version (default: the newest)")
    parser.add_argument("--arch", default="amd64")
    args = parser.parse_args()
    repo = Repository(args.repository)
    print(f"{args.package} versions: {', '.join(repo.versions(args.package, args.arch)) or 'none'}")
    pkg = repo.package(args.package, version=args.version, arch=args.arch)
    if pkg is None:
        raise SystemExit(f"{args.repository}: no {args.package} {args.version} for {args.arch}")
    print(f"{pkg.source}: {len(pkg.files())} files")
    with tempfile.TemporaryDirectory() as d:
        binary = f"{d}/{args.path.rsplit('/', 1)[-1]}"
        pkg.extract(args.path, binary)
        res = subprocess.run([binary], capture_output=True, text=True, timeout=10, check=False)
        print((res.stdout + res.stderr).strip().splitlines()[0])


if __name__ == "__main__":
    main()
