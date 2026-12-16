"""The scope of each method that reaches the site: what the method can do there. A role is a set of
scopes. The MCP server (ktest_api.mcp_server) offers a method only if its scope is in the role.

A tag only records the scope. It changes nothing in the method:

    @Scope.READ
    def journal(self, ...) -> Journal: ...

    scope_of(Node.journal)  # Scope.READ
"""

import enum
from collections.abc import Callable
from typing import TypeVar

F = TypeVar("F", bound=Callable[..., object])

_ATTR = "_ktest_scope"


class Scope(enum.StrEnum):
    READ = "read"  # reads the site; with sudo=False it needs no root
    READ_ROOT = "read-root"  # reads the site; needs root on the node
    PROBE = "probe"  # sends test traffic between endpoints
    K8S_WRITE = "k8s-write"  # creates or changes Kubernetes objects
    K8S_DELETE = "k8s-delete"  # deletes Kubernetes objects
    NODE_WRITE = "node-write"  # changes files or containers on a node
    NODE_REBOOT = "node-reboot"  # reboots a node or changes its power
    RUN = "run"  # runs a command that the caller gives

    def __call__(self, fn: F) -> F:
        """Tag a method with this scope, and return the method."""
        setattr(fn, _ATTR, self)
        return fn


def scope_of(fn: Callable[..., object]) -> Scope | None:
    """The scope of a method, or None if it has no tag."""
    value = getattr(fn, _ATTR, None)
    return value if isinstance(value, Scope) else None


ROLES: dict[str, frozenset[Scope]] = {
    "readonly": frozenset({Scope.READ}),
}
