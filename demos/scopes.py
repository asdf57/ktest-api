"""Print the methods of each scope, and the scopes of each role. No session.

uv run python demos/scopes.py
"""

import inspect

from ktest_api import _api, cri, net, osb, shields
from ktest_api.scope import ROLES, Scope, scope_of


def main() -> None:
    by_scope: dict[Scope, list[str]] = {s: [] for s in Scope}
    for module in (_api, cri, net, osb, shields):
        for cls_name, cls in inspect.getmembers(module, inspect.isclass):
            if cls.__module__ != module.__name__:
                continue  # a class that the module imports
            for name, member in vars(cls).items():
                scope = scope_of(member) if inspect.isfunction(member) else None
                if scope is not None:
                    by_scope[scope].append(f"{cls_name}.{name}")
    for scope, methods in by_scope.items():
        print(f"{scope}: {', '.join(methods)}\n")
    for role, scopes in ROLES.items():
        print(f"role {role}: {', '.join(sorted(scopes))}")


if __name__ == "__main__":
    main()
