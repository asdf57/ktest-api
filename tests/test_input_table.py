"""The input table (tests/input_cases.py): each bad value of each structured parameter of each public method
gives a clean refusal, or goes out as one literal argument. A case ID names the method, the parameter and the
attack, for example "Node.file.path:traversal-dotdot"."""

import collections.abc
import contextlib
import fnmatch
import importlib
import inspect
import pathlib
import pkgutil
import types
import typing
from typing import Any

import pytest
from _fake import Fake
from input_cases import BUGS, SKIPPED, TABLE, Case, Target, argument, bug_of, cases, make_env, outcome, patches, placed

import ktest_api
from ktest_api import Duration

CASES = cases()


def run(target: Target, value: Any, tmp: pathlib.Path) -> tuple[list[Any], BaseException | None]:
    """Call the target with the value in a fresh environment in tmp.

    Returns:
        The calls that the fakes record (without the list of the nodes), and the exception of the call (None
        if it returns).

    Raises:
        Nothing."""
    tmp.mkdir()
    fake = Fake()
    env = make_env(fake, str(tmp))
    start = len(fake.calls)
    error: BaseException | None = None
    with contextlib.ExitStack() as stack:
        for patch in patches(fake):
            stack.enter_context(patch)
        try:
            target.call(env, placed(value, str(tmp)))
        except Exception as e:  # noqa: BLE001  # outcome() judges each exception
            error = e
    return [c for c in fake.calls[start:] if c[0] != "node_list"], error


def param(case: Case) -> Any:
    """The pytest param of a case: strict xfail if BUGS has its ID. Raises nothing."""
    bug = bug_of(case.id)
    marks = [pytest.mark.xfail(reason=bug, strict=True)] if bug else []
    return pytest.param(case, id=case.id, marks=marks)


@pytest.mark.parametrize("case", [param(c) for c in CASES])
def test_input(case: Case, tmp_path: pathlib.Path) -> None:
    base, _ = run(case.target, valid(case.target), tmp_path / "base")
    calls, error = run(case.target, argument(case), tmp_path / "case")
    problem = outcome(case, error, base, calls)
    assert problem == "", f"{case.id}: {problem}"


def valid(target: Target) -> Any:
    """The argument of the valid value of a target. Raises nothing."""
    return argument(Case(target, "valid", target.base))


@pytest.mark.parametrize("target", [pytest.param(t, id=t.name) for t in TABLE])
def test_the_valid_value_works(target: Target, tmp_path: pathlib.Path) -> None:
    calls, error = run(target, valid(target), tmp_path / "valid")
    assert error is None or isinstance(error, ktest_api.Error), f"{target.name}: {error!r}"
    if target.sends:
        assert calls, f"{target.name}: the valid value sends nothing, so the cases check nothing"


def target_named(name: str) -> Target:
    """The target of the table with the name. Raises StopIteration if there is none."""
    return next(t for t in TABLE if t.name == name)


def test_the_judge_finds_an_option_a_split_and_an_escape() -> None:
    pull = Case(target_named("Cri.pull.image"), "dash", "-x")
    base = [("exec", {"cmd": ["crictl", "pull", "x"]})]
    assert "an option" in outcome(pull, None, base, [("exec", {"cmd": ["crictl", "pull", "-x"]})])
    after = [("exec", {"cmd": ["crictl", "pull", "--", "-x"]})]
    assert outcome(pull, None, [("exec", {"cmd": ["crictl", "pull", "--", "x"]})], after) == ""
    assert "splits" in outcome(pull, None, base, [("exec", {"cmd": ["crictl", "pull", "a", "b"]})])
    read = Case(target_named("Node.file.path[limits]"), "traversal-dotdot", "/etc/kubernetes/../shadow")
    base = [("exec", {"cmd": ["cat", "--", "/etc/kubernetes/a"]})]
    assert "escapes" in outcome(read, None, base, [("exec", {"cmd": ["cat", "--", read.value]})])


def test_the_judge_finds_a_write_from_a_read_and_an_internal_error() -> None:
    get = Case(target_named("Kubernetes.get.name"), "dash", "-x")
    base = [("k8s_get", {"name": "web"})]
    assert "write call" in outcome(get, None, [("k8s_patch", {"name": "web"})], [("k8s_patch", {"name": "-x"})])
    assert "internal error" in outcome(get, KeyError("x"), base, [])
    assert outcome(get, ktest_api.InvalidValue("x"), base, []) == ""


def test_each_bug_has_a_case() -> None:
    ids = [c.id for c in CASES]
    for pattern in BUGS:
        assert any(fnmatch.fnmatchcase(i, pattern) for i in ids), f"BUGS has no case for {pattern}"


def test_each_structured_parameter_has_a_target_or_a_reason() -> None:
    covered = {f"{t.cls.__name__}.{t.method}.{t.param}" for t in TABLE}
    missing = [
        name
        for name in structured_params()
        if name not in covered and not any(name == k or name.startswith(k + ".") for k in SKIPPED)
    ]
    assert not missing, f"add a Target to TABLE or a reason to SKIPPED: {missing}"


def structured_params() -> list[str]:
    """The structured parameters of the public methods of the public classes of ktest_api: each parameter
    whose type has str, as "Class.method.param". The types come from the signatures (typing.get_type_hints).
    Raises nothing."""
    found: list[str] = []
    for info in pkgutil.iter_modules(ktest_api.__path__):
        if info.name.startswith("_"):
            continue
        module = importlib.import_module(f"ktest_api.{info.name}")
        for cls in vars(module).values():
            if inspect.isclass(cls) and cls.__module__ == module.__name__ and not cls.__name__.startswith("_"):
                found += [f"{cls.__name__}.{m}.{p}" for m, p in _str_params(cls, module)]
    return found


def _str_params(cls: type, module: types.ModuleType) -> list[tuple[str, str]]:
    """The (method, parameter) pairs of the public methods of the class whose type has str. Raises
    nothing."""
    names = {**vars(ktest_api), **vars(module)}
    pairs: list[tuple[str, str]] = []
    for method, fn in vars(cls).items():
        if method.startswith("_") or not inspect.isfunction(fn):
            continue
        hints = typing.get_type_hints(fn, globalns=names)
        pairs += [(method, p) for p, hint in hints.items() if p != "return" and _has_str(hint)]
    return pairs


def _has_str(hint: Any) -> bool:
    """Tells if a type has str: str, a Literal of str, or a union, list or mapping with str. Raises nothing."""
    if hint is str:
        return True
    if hint == Duration:
        return False  # seconds() checks a duration, and the command gets a number
    origin = typing.get_origin(hint)
    if origin is typing.Literal:
        return any(isinstance(a, str) for a in typing.get_args(hint))
    if origin is collections.abc.Callable:
        return False
    return any(_has_str(a) for a in typing.get_args(hint) if not isinstance(a, list))
