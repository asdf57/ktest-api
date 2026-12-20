"""Shields: a product on the cluster. A Shield (shields.ktest.io/v1) is a namespaced custom resource.
spec.protect is the requested state. The controller (the pods with app=shield in shields-system) sets
status.protected to the same value.

    from ktest_api import shields

    s = shields.Shields(api)
    s.objects(namespace="a")                       # the Shield objects (Shield)
    s.pods()                                       # the controller pods (Pod)
    t.check(s.expect_all_protected(namespace="a"))
    t.wait.until(lambda: s.expect_all_protected(namespace="a"), timeout="1m")

The product is not a part of ktest-api. In ktest, make kind installs it on the kind cluster
(hack/shields.yaml).
"""

from dataclasses import dataclass, field
from typing import Any

from ktest_api import Expectation, Platform, Pod

API_VERSION = "shields.ktest.io/v1"
KIND = "Shield"
NAMESPACE = "shields-system"  # the namespace of the controller
POD_SELECTOR = "app=shield"


@dataclass
class Shield:
    """A Shield object. protected is None until the controller sets status.protected."""

    name: str
    namespace: str
    protect: bool  # spec.protect: the requested state
    protected: bool | None  # status.protected: the state that the controller reports
    raw: dict[str, Any] = field(compare=False, repr=False)  # the full object

    @classmethod
    def from_raw(cls, raw: dict[str, Any]) -> "Shield":
        """A Shield from its object in the API. A missing field gets its empty value.

        Returns:
            The Shield.

        Raises:
            Nothing."""
        meta = raw.get("metadata") or {}
        protected = (raw.get("status") or {}).get("protected")
        return cls(
            name=str(meta.get("name") or ""),
            namespace=str(meta.get("namespace") or ""),
            protect=(raw.get("spec") or {}).get("protect") is True,
            protected=protected if isinstance(protected, bool) else None,
            raw=raw,
        )


class Shields:
    """A client for the Shield objects and the controller. api: a ktest-api Platform, or t in a ktest
    test. The scope (the namespace) is a keyword of each call."""

    def __init__(self, api: Platform) -> None:
        """Keep the Platform. The constructor sends no request. Raises nothing."""
        self.api = api

    def objects(self, namespace: str | None = None) -> list[Shield]:
        """The Shield objects of the namespace (None: all namespaces).

        Returns:
            The objects. The list is empty if there is none.

        Raises:
            InvalidValue: the namespace has a wrong form.
            KubeError: the API does not know the kind, or refuses the call (a StatusError with .code).
            Unreachable: the API does not answer.
            JSONError: the answer of the API is not JSON.
            WaitTimeout: the API does not answer in time."""
        found = self.api.k8s.list(API_VERSION, KIND, namespace=namespace, all_namespaces=namespace is None)
        return [Shield.from_raw(o) for o in found]

    def pods(self) -> list[Pod]:
        """The controller pods.

        Returns:
            The pods. The list is empty if no controller pod exists.

        Raises:
            KubeError: the API does not know the kind, or refuses the call (a StatusError with .code).
            Unreachable: the API does not answer.
            JSONError: the answer of the API is not JSON.
            WaitTimeout: the API does not answer in time."""
        return self.api.k8s.pods(namespace=NAMESPACE, selector=POD_SELECTOR)

    def installed(self) -> bool:
        """Tells if the Shield CRD exists.

        Returns:
            True if the CRD exists. False if it does not exist.

        Raises:
            KubeError: the API does not know the kind, or refuses the call (a StatusError with .code).
            Unreachable: the API does not answer.
            JSONError: the answer of the API is not JSON.
            WaitTimeout: the API does not answer in time."""
        return (
            self.api.k8s.get("apiextensions.k8s.io/v1", "CustomResourceDefinition", "shields.shields.ktest.io")
            is not None
        )

    def expect_controller_running(self) -> Expectation:
        """Judge: at least one controller pod runs.

        Returns:
            The Expectation. It passes if at least one controller pod runs. With no pods, it fails.

        Raises:
            KubeError: the API does not know the kind, or refuses the call (a StatusError with .code).
            Unreachable: the API does not answer.
            JSONError: the answer of the API is not JSON.
            WaitTimeout: the API does not answer in time."""
        pods = self.pods()
        names = [p.name for p in pods]
        running = [p.name for p in pods if p.running]
        return Expectation("the shield controller runs", bool(running), evidence={"pods": names, "running": running})

    def expect_all_protected(self, namespace: str | None = None) -> Expectation:
        """Judge: each Shield is protected, and there is at least one Shield.

        Returns:
            The Expectation. It fails if a Shield is not protected, or if there is no Shield.

        Raises:
            InvalidValue: the namespace has a wrong form.
            KubeError: the API does not know the kind, or refuses the call (a StatusError with .code).
            Unreachable: the API does not answer.
            JSONError: the answer of the API is not JSON.
            WaitTimeout: the API does not answer in time."""
        objs = self.objects(namespace)
        bad = [o.name for o in objs if o.protected is not True]
        return Expectation(
            "all shields protected", bool(objs) and not bad, evidence={"shields": len(objs), "unprotected": bad}
        )


__all__ = ["API_VERSION", "KIND", "NAMESPACE", "POD_SELECTOR", "Shield", "Shields"]
