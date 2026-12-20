"""Shields: a product on the cluster. A Shield (shields.ktest.io/v1) is a namespaced custom resource.
spec.protect is the requested state. The controller (the pods with app=shield in shields-system) sets
status.protected to the same value.

    from ktest_api import shields

    s = shields.Shields(api)
    s.objects(namespace="a")                       # the Shield objects (Json)
    s.pods()                                       # the controller pods (Pod)
    t.check(s.expect_all_protected(namespace="a"))
    t.wait.until(lambda: s.expect_all_protected(namespace="a"), timeout="1m")

The product is not a part of ktest-api. In ktest, make kind installs it on the kind cluster
(hack/shields.yaml).
"""

from ktest_api import Expectation, Json, JSONValue, Platform, Pod

API_VERSION = "shields.ktest.io/v1"
KIND = "Shield"
NAMESPACE = "shields-system"  # the namespace of the controller
POD_SELECTOR = "app=shield"


class Shields:
    """A client for the Shield objects and the controller. api: a ktest-api Platform, or t in a ktest
    test. The scope (the namespace) is a keyword of each call."""

    def __init__(self, api: Platform) -> None:
        self.api = api

    def objects(self, namespace: str | None = None) -> list[Json]:
        """The Shield objects of the namespace (None: all namespaces).

        Returns:
            The objects. The list is empty if there is none.

        Raises:
            InvalidValue: the namespace has a wrong form.
            KubeError: the Kubernetes API refuses the call or does not answer."""
        return self.api.k8s.list(API_VERSION, KIND, namespace=namespace, all_namespaces=namespace is None)

    def pods(self) -> list[Pod]:
        """The controller pods.

        Returns:
            The pods. The list is empty if no controller pod exists.

        Raises:
            KubeError: the Kubernetes API refuses the call or does not answer."""
        return self.api.k8s.pods(namespace=NAMESPACE, selector=POD_SELECTOR)

    def installed(self) -> bool:
        """Tells if the Shield CRD exists.

        Returns:
            True if the CRD exists.

        Raises:
            KubeError: the Kubernetes API refuses the call or does not answer."""
        return (
            self.api.k8s.get("apiextensions.k8s.io/v1", "CustomResourceDefinition", "shields.shields.ktest.io")
            is not None
        )

    def expect_controller_running(self) -> Expectation:
        """Judge: at least one controller pod runs.

        Returns:
            The Expectation.

        Raises:
            KubeError: the Kubernetes API refuses the call or does not answer."""
        pods = self.pods()
        names: list[JSONValue] = [p.name for p in pods]
        running: list[JSONValue] = [p.name for p in pods if p.running]
        return Expectation("the shield controller runs", bool(running), evidence={"pods": names, "running": running})

    def expect_all_protected(self, namespace: str | None = None) -> Expectation:
        """Judge: each Shield is protected, and there is at least one Shield.

        Returns:
            The Expectation.

        Raises:
            InvalidValue: the namespace has a wrong form.
            KubeError: the Kubernetes API refuses the call or does not answer.
            JSONError: a Shield has no name, or its status.protected is not a boolean."""
        objs = self.objects(namespace)
        bad: list[JSONValue] = [
            o.str("metadata", "name") for o in objs if not o.bool("status", "protected", default=False)
        ]
        return Expectation(
            "all shields protected", bool(objs) and not bad, evidence={"shields": len(objs), "unprotected": bad}
        )


__all__ = ["API_VERSION", "KIND", "NAMESPACE", "POD_SELECTOR", "Shields"]
