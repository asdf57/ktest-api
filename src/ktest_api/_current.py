"""The link from the objects to the engine. The engine runs in the same process: a call on a Node or
on k8s is a method call on the current engine (a ktest run, or a session of connect())."""

from collections.abc import Callable
from typing import TYPE_CHECKING, ParamSpec, TypeVar

if TYPE_CHECKING:
    from .engine.engine import Engine

P = ParamSpec("P")
R = TypeVar("R")


class KtestError(Exception):
    """An engine call failed."""


class GuardRefused(KtestError):
    """A guard refused the call (another node is still disrupted, or a reboot is not confirmed)."""


class Cancelled(BaseException):
    """The session stops. Cancelled derives from BaseException, so `except Exception` does not
    catch it."""


class _Current:  # pylint: disable=too-few-public-methods
    engine: "Engine | None" = None


def attach(e: "Engine | None") -> None:
    """Make `e` the engine of the calls in this process (None: no engine)."""
    _Current.engine = e


def engine() -> "Engine":
    """The engine of this process.

    Raises RuntimeError if no session is open."""
    if _Current.engine is None:
        raise RuntimeError("no engine: open a session with ktest_api.connect()")
    return _Current.engine


def call(fn: Callable[P, R], *args: P.args, **kwargs: P.kwargs) -> R:
    """Call an engine method. Raises Cancelled if the session stops. Raises KtestError for each other
    engine error."""
    e = engine()
    if e.ctx.err() is not None:
        raise Cancelled("the session is being stopped")
    try:
        return fn(*args, **kwargs)
    except KtestError:
        raise
    except Exception as ex:
        if e.ctx.err() is not None:
            raise Cancelled(f"the session is being stopped: {ex}") from ex
        raise KtestError(str(ex)) from ex
