"""Write a client for a system: a class that takes its settings and gets the node in each method.

A client is a plain class over the public API (import ktest_api). ktest_api/osb.py and
ktest_api/shields.py are full examples. The demo changes nothing.

    python3 demos/extension.py
"""

from lab import NODE, config

from ktest_api import Node, connect


class Kubelet:
    """Data about the kubelet of a node."""

    def version(self, node: Node) -> str:
        return node.run("kubelet --version").stdout.strip()

    def config_file(self, node: Node) -> str:
        """The path of the kubelet config file, from the command line of the kubelet process."""
        cmdline = node.run("tr '\\0' ' ' < /proc/$(pgrep -xo kubelet)/cmdline", sudo=True).stdout
        for word in cmdline.split():
            if word.startswith("--config="):
                return word.removeprefix("--config=")
        return ""


with connect(config()) as api:
    target, kubelet = api.node(NODE), Kubelet()
    print(f"{NODE}: {kubelet.version(target)}, config {kubelet.config_file(target) or 'not set'}")
