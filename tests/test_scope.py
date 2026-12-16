"""Each public method of a class that reaches the site has a scope (ktest_api.scope), or is in LOCAL."""

import inspect
import unittest
from collections.abc import Callable

from ktest_api._api import K8s, Ansible, Node, NodeGroup, Nodes, Platform, Pod, Wait
from ktest_api.cri import Cri
from ktest_api.net import Endpoint, Probe
from ktest_api.osb import Osb
from ktest_api.scope import ROLES, Scope, scope_of
from ktest_api.shields import Shields

SITE_CLASSES = [Node, Pod, Endpoint, Probe, Cri, K8s, Wait, Nodes, NodeGroup, Ansible, Platform, Osb, Shields]

# The methods that do not reach the site: builders, data of this machine, and methods that only call
# the function of the caller.
LOCAL = {
    "Endpoint.at",
    "Endpoint.probe",
    "Probe.via",
    "Probe.count",
    "Probe.describe",
    "Nodes.run",
    "Nodes.get",
    "Nodes.others",
    "Nodes.group",
    "Nodes.group_vars",
    "NodeGroup.run",
    "Wait.until",
    "Platform.node",
    "Platform.log",
}


def public_methods() -> dict[str, Callable[..., object]]:
    """The public functions defined in the site classes, by "Class.method". Properties are data."""
    found: dict[str, Callable[..., object]] = {}
    for cls in SITE_CLASSES:
        for name, member in vars(cls).items():
            if not name.startswith("_") and inspect.isfunction(member):
                found[f"{cls.__name__}.{name}"] = member
    return found


def sample() -> int:
    return 1


class ScopeTest(unittest.TestCase):
    def test_each_site_method_has_a_scope(self) -> None:
        missing = [k for k, fn in public_methods().items() if k not in LOCAL and scope_of(fn) is None]
        self.assertEqual(missing, [], "tag these methods with @Scope.<scope>, or add them to LOCAL")

    def test_local_methods_have_no_scope(self) -> None:
        methods = public_methods()
        self.assertEqual(sorted(LOCAL - methods.keys()), [], "LOCAL names a method that does not exist")
        tagged = [k for k in LOCAL if scope_of(methods[k]) is not None]
        self.assertEqual(tagged, [])

    def test_tag_keeps_the_method(self) -> None:
        self.assertIs(Scope.READ(sample), sample)
        self.assertEqual(sample(), 1)
        self.assertEqual(scope_of(sample), Scope.READ)
        self.assertEqual(scope_of(len), None)

    def test_readonly_role_only_reads(self) -> None:
        self.assertEqual(ROLES["readonly"], {Scope.READ})


if __name__ == "__main__":
    unittest.main()
