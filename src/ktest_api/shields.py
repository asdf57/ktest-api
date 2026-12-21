"""Shields: a product on the cluster. A Shield (shields.ktest.io/v1) is a namespaced custom resource.
spec.protect is the requested state. The controller (the pods with app=shield in shields-system) sets
status.protected to the same value.

    from ktest_api import shields

    s = shields.Shields(api.k8s)                   # api: a Platform; t.k8s in a ktest test
    s.shields(namespace="a")                       # the Shield objects (Shield)
    s.pods()                                       # the controller pods (Pod)
    t.check(s.expect_all_protected(namespace="a"))
    t.wait.until(lambda: s.expect_all_protected(namespace="a"), timeout="1m")

The product is not a part of ktest-api. In ktest, make kind installs it on the kind cluster
(hack/shields.yaml).
"""

from dataclasses import dataclass, field
from typing import Any

from ktest_api import Expectation, Items, JSONError, Kubernetes, Pod, _values
from ktest_api._util import raw_data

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
    raw: dict[str, Any] | None = field(default=None, compare=False, repr=False)  # the full object

    @classmethod
    def from_raw(cls, obj: dict[str, Any], raw: bool = False) -> "Shield":
        """A Shield from its object in the API. A missing or null field gets its empty value.
        raw=True: .raw holds the API object. Else .raw is None.

        Returns:
            The Shield.

        Raises:
            JSONError: the object, metadata, spec or status is not an object, or spec.protect or
                status.protected is not a bool. The message names the Shield and the field."""
        if not isinstance(obj, dict):
            raise JSONError(f"Shield: the API object is not a JSON object: {str(obj)[:100]!r}")
        meta = _section(obj, "Shield ?", "metadata")
        what = f"Shield {meta.get('namespace') or ''}/{meta.get('name') or '?'}"
        protect = _flag(_section(obj, what, "spec"), what, "spec.protect")
        return cls(
            name=str(meta.get("name") or ""),
            namespace=str(meta.get("namespace") or ""),
            protect=protect is True,
            protected=_flag(_section(obj, what, "status"), what, "status.protected"),
            raw=raw_data(raw, obj),
        )


def _section(raw: dict[str, Any], what: str, key: str) -> dict[str, Any]:
    """Get a part of an API object, for example spec.

    Returns:
        The part, or {} if it is missing or null.

    Raises:
        JSONError: the part is not an object. The message names the object and the key."""
    found = raw.get(key)
    if found is None:
        return {}
    if not isinstance(found, dict):
        raise JSONError(f"{what}: {key} is not an object: {str(found)[:100]!r}")
    return found


def _flag(part: dict[str, Any], what: str, name: str) -> bool | None:
    """Get a bool field of a part of an API object. name is the path, for example "spec.protect".

    Returns:
        The bool, or None if the field is missing or null.

    Raises:
        JSONError: the field is not a bool. The message names the object and the field."""
    value = part.get(name.rsplit(".", 1)[-1])
    if value is not None and not isinstance(value, bool):
        raise JSONError(f"{what}: {name} is not a bool: {str(value)[:100]!r}")
    return value


class Shields:
    """A client for the Shield objects and the controller. k8s: the Kubernetes client (api.k8s of a
    Platform, or t.k8s in a ktest test). The scope (the namespace) is a keyword of each call."""

    def __init__(self, k8s: Kubernetes) -> None:
        """Keep the Kubernetes client. The constructor sends no request.

        Raises:
            TypeError: k8s is not a Kubernetes."""
        self.k8s = _values.instance(k8s, Kubernetes, "k8s")

    def shields(self, namespace: str | None = None, limit: int | None = None, raw: bool = False) -> Items[Shield]:
        """The Shield objects of the namespace (None: all namespaces). limit is as in k8s.list(): the API
        sends at most limit objects.
        raw=True: .raw holds the API object. Else .raw is None.

        Returns:
            The objects, as Items. The list is empty if there is none. .truncated is as in k8s.list().

        Raises:
            InvalidValue: the namespace has a wrong form, or limit is less than 1.
            Refused: Limits.kinds does not have the kind Shield. Nothing is sent.
            TypeError: the namespace is not a str, limit is not an int, or raw is not a bool. Nothing is sent.
            KubeError: the API does not know the kind, or refuses the call (a StatusError with .code).
            Unreachable: the API does not answer.
            JSONError: the answer of the API is not a JSON object, or a Shield has a field of a wrong type
                (Shield.from_raw).
            WaitTimeout: the API does not answer in 60 s."""
        _values.boolean(raw, "raw")
        found = self.k8s.list(API_VERSION, KIND, namespace=namespace, all_namespaces=namespace is None, limit=limit)
        return Items((Shield.from_raw(o, raw) for o in found), found.truncated)

    def pods(self, limit: int | None = None, raw: bool = False) -> Items[Pod]:
        """The controller pods. limit is as in k8s.pods(): the API sends at most limit pods.
        raw=True: .raw holds the API object. Else .raw is None.

        Returns:
            The pods, as Items. The list is empty if no controller pod exists. .truncated is as in
            k8s.pods().

        Raises:
            InvalidValue: limit is less than 1.
            TypeError: limit is not an int, or raw is not a bool. Nothing is sent.
            Refused: Limits.kinds does not have the kind Pod. Nothing is sent.
            KubeError: the API does not know the kind, or refuses the call (a StatusError with .code).
            Unreachable: the API does not answer.
            JSONError: the answer of the API is not a JSON object, or a field has a wrong type.
            WaitTimeout: the API does not answer in 60 s."""
        return self.k8s.pods(namespace=NAMESPACE, label_selector=POD_SELECTOR, limit=limit, raw=raw)

    def installed(self) -> bool:
        """Tells if the Shield CRD exists.

        Returns:
            True if the CRD exists. False if it does not exist.

        Raises:
            Refused: Limits.kinds does not have the kind CustomResourceDefinition. Nothing is sent.
            KubeError: the API does not know the kind, or refuses the call (a StatusError with .code).
            Unreachable: the API does not answer.
            JSONError: the answer of the API is not a JSON object.
            WaitTimeout: the API does not answer in 60 s."""
        return (
            self.k8s.get("apiextensions.k8s.io/v1", "CustomResourceDefinition", "shields.shields.ktest.io") is not None
        )

    def expect_controller_running(self) -> Expectation:
        """Judge: at least one controller pod runs.

        Returns:
            The Expectation. It passes if at least one controller pod runs. With no pods, it fails.

        Raises:
            Refused: Limits.kinds does not have the kind Pod. Nothing is sent.
            KubeError: the API does not know the kind, or refuses the call (a StatusError with .code).
            Unreachable: the API does not answer.
            JSONError: the answer of the API is not a JSON object, or a field has a wrong type.
            WaitTimeout: the API does not answer in 60 s."""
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
            Refused: Limits.kinds does not have the kind Shield. Nothing is sent.
            TypeError: the namespace is not a str. Nothing is sent.
            KubeError: the API does not know the kind, or refuses the call (a StatusError with .code).
            Unreachable: the API does not answer.
            JSONError: the answer of the API is not a JSON object, or a Shield has a field of a wrong type
                (Shield.from_raw).
            WaitTimeout: the API does not answer in 60 s."""
        objs = self.shields(namespace)
        bad = [o.name for o in objs if o.protected is not True]
        return Expectation(
            "all shields protected", bool(objs) and not bad, evidence={"shields": len(objs), "unprotected": bad}
        )


__all__ = ["API_VERSION", "KIND", "NAMESPACE", "POD_SELECTOR", "Shield", "Shields"]
