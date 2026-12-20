"""Each public function and method of ktest-api tells what it returns and what it raises."""

import inspect
import unittest
from collections.abc import Callable, Iterator
from typing import Any

import ktest_api
from ktest_api import (
    ansible,
    concourse,
    cri,
    deb,
    device,
    journal,
    kubernetes,
    net,
    node,
    osb,
    platform,
    registry,
    result,
    shields,
    systemd,
    wait,
)

# Json is a dict with typed reads. Its design is open, so this check does not cover it yet.
SKIP = {"Json"}
# The public modules. A user also gets their classes from a call, for example node.cri (Cri) or
# netns.probe() (Probe). The MCP server is not in the list: its tools are for an agent.
MODULES = (
    ansible,
    concourse,
    cri,
    deb,
    device,
    journal,
    kubernetes,
    net,
    node,
    osb,
    platform,
    registry,
    result,
    shields,
    systemd,
    wait,
)


def public_classes() -> Iterator[type]:
    seen: set[type] = set()
    names = [getattr(ktest_api, n) for n in ktest_api.__all__ if n not in SKIP]
    for module in MODULES:
        names += [
            v
            for n, v in vars(module).items()
            if not n.startswith("_") and inspect.isclass(v) and v.__module__ == module.__name__
        ]
    for obj in names:
        if inspect.isclass(obj) and obj.__module__.startswith("ktest_api.") and not issubclass(obj, BaseException):
            if obj not in seen and obj.__name__ not in SKIP:
                seen.add(obj)
                yield obj


def public_functions() -> Iterator[tuple[str, Callable[..., Any], bool]]:
    """(name, function, returns a value) for each public function, method and property."""
    for n in ktest_api.__all__:
        obj = getattr(ktest_api, n)
        if inspect.isfunction(obj) and obj.__module__.startswith("ktest_api."):
            yield n, obj, returns_value(obj)
    for cls in public_classes():
        for name, member in vars(cls).items():
            if name.startswith("_"):
                continue
            if isinstance(member, property) and member.fget is not None:
                yield f"{cls.__name__}.{name}", member.fget, True
            elif isinstance(member, (staticmethod, classmethod)):
                yield f"{cls.__name__}.{name}", member.__func__, returns_value(member.__func__)
            elif inspect.isfunction(member):
                yield f"{cls.__name__}.{name}", member, returns_value(member)


def returns_value(fn: Callable[..., Any]) -> bool:
    ret = inspect.signature(fn).return_annotation
    return ret not in (None, "None", inspect.Signature.empty)


class DocsTest(unittest.TestCase):
    def test_each_public_function_tells_returns_and_raises(self) -> None:
        missing = []
        for name, fn, value in public_functions():
            doc = inspect.getdoc(fn) or ""
            if "\nRaises:" not in "\n" + doc:
                missing.append(f"{name}: no Raises:")
            if value and "\nReturns:" not in "\n" + doc:
                missing.append(f"{name}: no Returns:")
        self.assertEqual(missing, [], f"{len(missing)} docstrings are not complete:\n" + "\n".join(missing))


if __name__ == "__main__":
    unittest.main()
