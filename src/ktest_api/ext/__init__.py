"""Extensions: classes that add the methods of one product or one system to the API.

A node extension wraps one node (NodeExtension). A cluster extension wraps the API, for a product
or a custom resource on the cluster (ClusterExtension). README.md in this directory tells how to
write and use an extension. osb.py (a node extension) and shields.py (a cluster extension) are
examples. An extension uses only the public API (import ktest_api). An extension outside ktest-api
must do the same.
"""

from ktest_api import Node, Platform


class NodeExtension:  # pylint: disable=too-few-public-methods
    """The base of a node extension. self.node is the node. For example: Osb(node).entry()."""

    def __init__(self, node: Node) -> None:
        self.node = node


class ClusterExtension:  # pylint: disable=too-few-public-methods
    """The base of a cluster extension. self.api is the API (a session, or a ktest Test). For
    example: Shields(api).pods()."""

    def __init__(self, api: Platform) -> None:
        self.api = api


__all__ = ["ClusterExtension", "NodeExtension"]
