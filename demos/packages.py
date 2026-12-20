"""The Kubernetes packages that dpkg has installed on each node, against the newest in the
repository. The demo changes nothing.

    python demos/packages.py

A node that has the Kubernetes binaries from another source (not from packages) shows "not
installed".
"""

import logging
import os

import ktest_api
from ktest_api.deb import InstalledPackage, Repository, Version

INVENTORY = os.environ.get("KTEST_INVENTORY", "/homelab/inventory/inventory.yaml")
SSH_KEY = os.environ.get("KTEST_SSH_KEY", "~/.ssh/id_ansible_mgmt") or None
REPOSITORY = "https://pkgs.k8s.io/core:/stable:/v1.31/deb/"
PACKAGES = ("kubelet", "kubeadm", "kubectl", "kubernetes-cni", "cri-tools")

log = logging.getLogger("packages")


def describe(pkg: InstalledPackage | None, name: str, newest: str) -> str:
    """The installed version of the package against the newest version ("?": not known)."""
    if pkg is None:
        return f"{name}: not installed"
    state = "newest" if newest == "?" or Version(pkg.version) >= newest else f"newest is {newest}"
    return f"{name}: {pkg.version} ({state}{', held' if pkg.held else ''})"


def installed(node: ktest_api.Node) -> dict[str, InstalledPackage]:
    """The Kubernetes packages on the node, by name. Two dpkg-query calls."""
    return {p.name: p for p in node.dpkg.packages("kube*") + node.dpkg.packages("cri-tools")}


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    repo = Repository(REPOSITORY)
    newest = {name: (repo.versions(name) or ["?"])[0] for name in PACKAGES}
    with ktest_api.Platform(inventory=INVENTORY, ssh_key=SSH_KEY) as api:
        # All nodes at the same time.
        found = api.nodes.run(installed)
        for node, packages in zip(api.nodes, found):
            log.info("%s:", node.name)
            for name in PACKAGES:
                log.info("  %s", describe(packages.get(name), name, newest[name]))
            owner = node.dpkg.package_of("/opt/cni/bin/portmap")
            log.info("  /opt/cni/bin/portmap comes from: %s", owner or "no package")


if __name__ == "__main__":
    main()
