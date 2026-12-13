"""A fake engine for the tests of the objects. Their calls go to plain Python functions, not to an engine."""

import functools
import unittest
from collections.abc import Callable
from typing import Any, TypeAlias, override
from unittest import mock

from ktest_api import Platform, _current
from ktest_api.engine.proc import background

Handler: TypeAlias = Callable[..., Any]


class FakeEngine:
    """Answers each engine method by name, with the answer that the test set, or {}. Records the calls."""

    def __init__(self) -> None:
        self.ctx = background()
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.answers: dict[str, Handler] = {}

    def __getattr__(self, method: str) -> Handler:
        return functools.partial(self.handle, method)

    def handle(self, method: str, **params: Any) -> Any:
        """Record the call, and return the answer that the test set for the method, or {}."""
        self.calls.append((method, dict(params)))
        handler = self.answers.get(method)
        return handler(**params) if handler else {}


class SDKTestCase(unittest.TestCase):
    """self.answer(method, value or fn(**params)) sets what an engine method returns. self.calls
    records each call. self.t is a Platform that sends its calls to the fake engine."""

    @override
    def setUp(self) -> None:
        self.engine = FakeEngine()
        self.calls = self.engine.calls
        patcher = mock.patch.object(_current._Current, "engine", self.engine)  # pylint: disable=protected-access
        patcher.start()
        self.addCleanup(patcher.stop)
        self.t = Platform()

    def answer(self, method: str, value: Any) -> None:
        self.engine.answers[method] = value if callable(value) else (lambda **_: value)

    def methods(self) -> list[str]:
        return [m for m, _ in self.calls]
