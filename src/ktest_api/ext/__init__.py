"""Extensions: methods that a site or a family of tests adds to a Node.

An extension is a class that wraps one node. It gets the node in its constructor, and its methods
use the node's API (node.run, node.file, shell...):

    class Bmc(NodeExtension):
        def power(self) -> str:
            return shell(f"ipmitool -H {self.node.address}-bmc power status").stdout.strip()

    Bmc(node).power()

Thus an extension is typed like the rest of the API, and it needs no registration. One module in
ktest_api/ext/ for each extension; osb.py is an example.

An extension for a custom resource, or for a product on the cluster, is one class that gets the API
(not a node). Each method gets the objects that it needs, with the scope as a keyword of the call. A
check method returns an Expectation; the other methods return Json, Pod or Node:

    class Shields:
        def __init__(self, api: Platform) -> None:
            self.api = api

        def expect_all_protected(self, namespace: str | None = None) -> Expectation:
            objs = self.api.k8s.list("demo.ktest.io/v1", "Shield", namespace=namespace,
                                     all_namespaces=namespace is None)
            ...

ktest's demos/crd_extension.py is a full example.
"""

from .._api import Node


class NodeExtension:  # pylint: disable=too-few-public-methods
    """The base of a node extension: self.node is the node."""

    def __init__(self, node: Node) -> None:
        self.node = node


__all__ = ["NodeExtension"]
