"""Shields: a product on the cluster. A Shield (shields.ktest.io/v1) is a namespaced custom resource.
spec.protect is the wish. The controller (the pods with app=shield in shields-system) sets
status.protected to the same value.

    from ktest_api.ext.shields import Shields

    shields = Shields(api)
    shields.objects(namespace="a")                 # the Shield objects (Json)
    shields.pods()                                 # the controller pods (Pod)
    t.check(shields.expect_all_protected(namespace="a"))
    t.wait.until(lambda: shields.expect_all_protected(namespace="a"), timeout="1m")

MANIFEST is the file that installs the product: kubectl apply -f <MANIFEST>.
"""

import os

from .._api import Pod
from ..net import Expectation
from .._json import Json, JSONValue
from . import ClusterExtension

API_VERSION = "shields.ktest.io/v1"
KIND = "Shield"
NAMESPACE = "shields-system"  # the namespace of the controller
POD_SELECTOR = "app=shield"
MANIFEST = os.path.join(os.path.dirname(os.path.abspath(__file__)), "shields.yaml")


class Shields(ClusterExtension):
    """The Shield objects and the controller. The scope (the namespace) is a keyword of each call."""

    def objects(self, namespace: str | None = None) -> list[Json]:
        """The Shield objects of the namespace (None: all namespaces)."""
        return self.api.k8s.list(API_VERSION, KIND, namespace=namespace, all_namespaces=namespace is None)

    def pods(self) -> list[Pod]:
        """The controller pods."""
        return self.api.k8s.pods(namespace=NAMESPACE, selector=POD_SELECTOR)

    def installed(self) -> bool:
        """The CRD exists."""
        return self.api.k8s.get("apiextensions.k8s.io/v1", "CustomResourceDefinition",
                                "shields.shields.ktest.io") is not None

    def expect_controller_running(self) -> Expectation:
        """At least one controller pod runs."""
        pods = self.pods()
        names: list[JSONValue] = [p.name for p in pods]
        running: list[JSONValue] = [p.name for p in pods if p.running]
        return Expectation("the shield controller runs", bool(running), evidence={"pods": names, "running": running})

    def expect_all_protected(self, namespace: str | None = None) -> Expectation:
        """Each Shield is protected, and there is at least one Shield."""
        objs = self.objects(namespace)
        bad: list[JSONValue] = [
            o.str("metadata", "name") for o in objs if not o.bool("status", "protected", default=False)
        ]
        return Expectation("all shields protected",
                           bool(objs) and not bad,
                           evidence={
                               "shields": len(objs),
                               "unprotected": bad
                           })


__all__ = ["API_VERSION", "KIND", "MANIFEST", "NAMESPACE", "POD_SELECTOR", "Shields"]
