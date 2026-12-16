"""Print the scope of each method that reaches the site, and the methods of each role. No session.

uv run python demos/scopes.py
"""

import inspect

from ktest_api._api import K8s, Ansible, Node, Platform, Pod, Wait
from ktest_api.cri import Cri
from ktest_api.net import Endpoint, Probe
from ktest_api.osb import Osb
from ktest_api.scope import ROLES, Scope, scope_of
from ktest_api.shields import Shields


def main() -> None:
    by_scope: dict[Scope, list[str]] = {s: [] for s in Scope}
    for cls in [Node, Pod, Endpoint, Probe, Cri, K8s, Wait, Ansible, Platform, Osb, Shields]:
        for name, member in vars(cls).items():
            scope = scope_of(member) if inspect.isfunction(member) else None
            if scope is not None:
                by_scope[scope].append(f"{cls.__name__}.{name}")
    for scope, methods in by_scope.items():
        print(f"{scope}: {', '.join(methods)}")
    for role, scopes in ROLES.items():
        print(f"role {role}: {', '.join(sorted(scopes))}")


if __name__ == "__main__":
    main()
