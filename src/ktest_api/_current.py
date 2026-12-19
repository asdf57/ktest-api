"""The exceptions of ktest-api, and call(): the one way that an object calls its engine.

Ctrl-C raises KeyboardInterrupt, as in any Python program. A running call stops at once: its child
processes are killed (engine/proc.py), and its `with` and `finally` blocks run."""

from collections.abc import Callable
from typing import TYPE_CHECKING, ParamSpec, TypeVar

if TYPE_CHECKING:
    from ._api import Result
    from .engine.engine import Engine

P = ParamSpec("P")
R = TypeVar("R")


class KtestError(Exception):
    """An engine call failed."""


class InvalidValue(KtestError, ValueError):
    """A method refuses a value before it sends anything: for example a unit name with a space."""


class CommandFailed(KtestError):
    """A node command exits with a code other than 0, and check=True."""

    def __init__(self, node: str, cmd: str, result: "Result") -> None:
        cause = result.stderr.strip() or result.stdout.strip() or "no output"  # mstflint writes errors to stdout
        super().__init__(f"{node}: `{cmd}` exited {result.rc}: {cause[:500]}")
        self.result = result


class Cancelled(BaseException):
    """The engine of the call was cancelled (its context ended), for example by ktest when a test
    stops. Cancelled derives from BaseException, so `except Exception` does not catch it."""


def call(e: "Engine", fn: Callable[P, R], *args: P.args, **kwargs: P.kwargs) -> R:
    """Call fn, a method of the engine e. Raises Cancelled if the context of e has ended. Raises
    KtestError for each other engine error."""
    if e.ctx.err() is not None:
        raise Cancelled("the calls are cancelled")
    try:
        return fn(*args, **kwargs)
    except KtestError as ex:
        if e.ctx.err() is not None:
            raise Cancelled(f"the calls are cancelled: {ex}") from ex
        raise
    except Exception as ex:
        if e.ctx.err() is not None:
            raise Cancelled(f"the calls are cancelled: {ex}") from ex
        raise KtestError(str(ex)) from ex
