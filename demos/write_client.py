"""Write a client for a system: a plain class. Its constructor takes the settings of the system, and
each method takes the node.

A client uses only the public API (import ktest_api). ktest_api/osb.py and ktest_api/shields.py are
full examples. The demo changes nothing.

    python demos/write_client.py
"""

import logging
import os

import ktest_api

INVENTORY = os.environ.get("KTEST_INVENTORY", "/homelab/inventory/inventory.yaml")
SSH_KEY = os.environ.get("KTEST_SSH_KEY", "~/.ssh/id_ansible_mgmt") or None
NODE = os.environ.get("KTEST_NODE", "beelink")

log = logging.getLogger("write_client")


class Kubelet:
    """Data about the kubelet of a node. binary: the name or the path of the kubelet binary."""

    def __init__(self, binary: str = "kubelet") -> None:
        self.binary = binary

    def version(self, node: ktest_api.Node) -> str:
        return node.run([self.binary, "--version"]).stdout.strip()

    def config_file(self, node: ktest_api.Node) -> str | None:
        """The path of the kubelet config file, from the command line of the kubelet process. None: the
        kubelet has no --config."""
        cmdline = node.run("tr '\\0' ' ' < /proc/$(pgrep -xo kubelet)/cmdline", sudo=True).stdout
        for word in cmdline.split():
            if word.startswith("--config="):
                return word.removeprefix("--config=")
        return None


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    with ktest_api.Platform(inventory=INVENTORY, ssh_key=SSH_KEY) as api:
        node, kubelet = api.node(NODE), Kubelet()
        if node is None:
            raise SystemExit(f"no node {NODE} in the inventory")
        log.info("%s: %s, config %s", node.name, kubelet.version(node), kubelet.config_file(node) or "not set")


if __name__ == "__main__":
    main()
