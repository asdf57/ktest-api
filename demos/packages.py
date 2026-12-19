"""The Kubernetes packages that dpkg has installed on each node, against the newest in the repository.
It changes nothing.

    python3 packages.py --inventory hosts.yaml --ssh-key ~/.ssh/id_ed25519 [--repository URL]

A node that has the Kubernetes binaries from another source (not from packages) shows "not
installed".
"""

import argparse

import ktest_api
from ktest_api.deb import InstalledPackage, Repository, Version

PACKAGES = ("kubelet", "kubeadm", "kubectl", "kubernetes-cni", "cri-tools")

parser = argparse.ArgumentParser()
parser.add_argument("--inventory", required=True)
parser.add_argument("--ssh-key", default="")
parser.add_argument("--repository", default="https://pkgs.k8s.io/core:/stable:/v1.31/deb/")
args = parser.parse_args()

repo = Repository(args.repository)
newest = {name: (repo.versions(name) or ["?"])[0] for name in PACKAGES}


def describe(pkg: InstalledPackage | None, name: str) -> str:
    if pkg is None:
        return f"{name}: not installed"
    state = "newest" if newest[name] == "?" or Version(pkg.version) >= newest[name] else f"newest is {newest[name]}"
    return f"{name}: {pkg.version} ({state}{', held' if pkg.held else ''})"


with ktest_api.Platform(inventory=args.inventory, ssh_key=args.ssh_key) as api:
    # Two dpkg-query calls for each node, on all nodes at the same time.
    found = api.nodes.run(
        lambda node: {p.name: p for p in node.dpkg.packages("kube*") + node.dpkg.packages("cri-tools")}
    )
    for node, installed in zip(api.nodes, found):
        print(f"{node.name}:")
        for package in PACKAGES:
            print("  " + describe(installed.get(package), package))
        owner = node.dpkg.package_of("/opt/cni/bin/portmap")
        print(f"  /opt/cni/bin/portmap comes from: {owner or 'no package'}")
