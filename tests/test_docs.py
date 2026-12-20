"""Each function and method of ktest-api tells what it returns and what it raises."""

import ast
import inspect
import pathlib
import re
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
    names = [getattr(ktest_api, n) for n in ktest_api.__all__]
    for module in MODULES:
        names += [
            v
            for n, v in vars(module).items()
            if not n.startswith("_") and inspect.isclass(v) and v.__module__ == module.__name__
        ]
    for obj in names:
        if inspect.isclass(obj) and obj.__module__.startswith("ktest_api.") and not issubclass(obj, BaseException):
            if obj not in seen:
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


# --- each function in the source, public and private -------------------------------------------

SRC = pathlib.Path(ktest_api.__file__).parent


def source_functions() -> Iterator[tuple[str, ast.FunctionDef, bool]]:
    """(place, function, public) for each function and method in src/ktest_api. A public function has a
    public name in a public class of a public module."""
    for path in sorted(SRC.glob("*.py")):
        tree = ast.parse(path.read_text())
        module_public = not path.name.startswith("_") or path.name == "__init__.py"
        for top in tree.body:
            members = top.body if isinstance(top, ast.ClassDef) else [top]
            class_public = not (isinstance(top, ast.ClassDef) and top.name.startswith("_"))
            for fn in members:
                if isinstance(fn, ast.FunctionDef) and not is_overload(fn):
                    public = module_public and class_public and not fn.name.startswith("_")
                    yield f"{path.name}:{fn.lineno} {fn.name}", fn, public


def is_overload(fn: ast.FunctionDef) -> bool:
    """True for an @overload stub: the docstring is on the function that has the code."""
    return any(isinstance(d, ast.Name) and d.id == "overload" for d in fn.decorator_list)


def direct_raises(fn: ast.FunctionDef) -> set[str]:
    """The exception classes that a raise statement of the function names: `raise X(...)` or `raise X`.
    A raise of a variable or of the result of a function is not counted."""
    found = set()
    for item in ast.walk(fn):
        if isinstance(item, ast.Raise) and item.exc is not None:
            exc = item.exc.func if isinstance(item.exc, ast.Call) else item.exc
            if isinstance(exc, ast.Name) and exc.id[:1].isupper():
                found.add(exc.id)
    return found


def returns_none(fn: ast.FunctionDef) -> bool:
    ret = fn.returns
    return ret is None or (isinstance(ret, ast.Constant) and ret.value is None)


class SourceDocsTest(unittest.TestCase):
    def test_each_function_has_a_docstring_that_tells_raises(self) -> None:
        """Each function and method has a docstring. It tells what the function raises, or "Raises:
        Nothing.", and what it returns."""
        wrong = []
        for place, fn, public in source_functions():
            doc = ast.get_docstring(fn) or ""
            if not doc:
                wrong.append(f"{place}: no docstring")
                continue
            if public:
                if "\nRaises:" not in "\n" + doc:
                    wrong.append(f"{place}: no Raises:")
                if not returns_none(fn) and "\nReturns:" not in "\n" + doc:
                    wrong.append(f"{place}: no Returns:")
            else:
                if not re.search(r"\b[Rr]aises?\b", doc):
                    wrong.append(f"{place}: does not tell what it raises")
                if not returns_none(fn) and not re.search(r"\b[Rr]eturns?\b", doc):
                    wrong.append(f"{place}: does not tell what it returns")
        self.assertEqual(wrong, [], f"{len(wrong)} docstrings are not complete:\n" + "\n".join(wrong))

    def test_each_direct_raise_is_in_the_docstring(self) -> None:
        """Each class in a raise statement of a function is in its docstring: in the Raises: section of
        a public function, anywhere in the docstring of a private one. The test does not follow calls:
        it does not find the exceptions that come from a called function."""
        wrong = []
        for place, fn, public in source_functions():
            doc = ast.get_docstring(fn) or ""
            text = doc.split("\nRaises:", 1)[1] if public and "\nRaises:" in doc else doc
            for name in sorted(direct_raises(fn)):
                if not re.search(rf"\b{name}\b", text):
                    wrong.append(f"{place}: raises {name}, but the docstring does not name it")
        self.assertEqual(wrong, [], f"{len(wrong)} raises are not documented:\n" + "\n".join(wrong))


if __name__ == "__main__":
    unittest.main()
