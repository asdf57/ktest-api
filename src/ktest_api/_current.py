"""The link from the objects to the engine. The engine runs in the same process: a call on a Node or
on k8s is a method call on the current engine (a ktest run, or a session of connect()).

A consumer stops the calls at two levels (DESIGN.md, section 7):
- interrupt(): a running call finishes, then raises Cancelled one time. Later calls work.
- cancel(): a running call ends at once. Each later call raises Cancelled.
ktest-api installs no signal handler. A consumer calls these functions."""

import functools
import threading
from collections.abc import Callable, Generator
from contextlib import contextmanager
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
    """The consumer stopped the calls (interrupt() or cancel()). Cancelled derives from
    BaseException, so `except Exception` does not catch it."""


class _Current:  # pylint: disable=too-few-public-methods
    engine: "Engine | None" = None
    interrupted: bool = False  # an interrupt waits


_lock = threading.Lock()
_local = threading.local()  # depth: the number of nested calls in this thread


def _depth() -> int:
    return int(getattr(_local, "depth", 0))


def attach(e: "Engine | None") -> None:
    """Make `e` the engine of the calls in this process (None: no engine)."""
    _Current.engine = e
    _Current.interrupted = False


def engine() -> "Engine":
    """The engine of this process.

    Raises RuntimeError if no session is open."""
    if _Current.engine is None:
        raise RuntimeError("no engine: open a session with ktest_api.connect()")
    return _Current.engine


def interrupt() -> None:
    """Stop gracefully: a call that runs now runs to completion, then raises Cancelled one time. If no
    call runs, the next call raises it. Calls in other threads also raise Cancelled while the interrupt
    waits. The interrupt ends when the main thread gets its Cancelled. Then calls work again, for
    example in a `finally` block. A signal handler can call it: Python runs signal handlers in the
    main thread."""
    with _lock:
        _Current.interrupted = True


def cancel() -> None:
    """Stop at once: a call that runs now ends (its remote command is killed, its wait ends) and
    raises Cancelled. Each later call raises Cancelled.

    Raises RuntimeError if no session is open."""
    engine().ctx.cancel()


def in_call() -> bool:
    """True while this thread runs a call of ktest-api. A consumer that raises an exception from a
    signal handler raises it only when this is False: an exception inside a call can leave a lock
    held."""
    return _depth() > 0


@contextmanager
def marked() -> Generator[None]:
    """Mark the block as a call (see in_call)."""
    _local.depth = _depth() + 1
    try:
        yield
    finally:
        _local.depth -= 1


def checkpoint() -> None:
    """Raise Cancelled if the calls are cancelled, or if an interrupt waits. In the main thread, this
    ends the interrupt."""
    e = _Current.engine
    if e is not None and e.ctx.err() is not None:
        raise Cancelled("the calls are cancelled")
    with _lock:
        if not _Current.interrupted:
            return
        if threading.current_thread() is threading.main_thread():
            _Current.interrupted = False
    raise Cancelled("interrupted")


def _outermost() -> bool:
    return _depth() == 0


def call(fn: Callable[P, R], *args: P.args, **kwargs: P.kwargs) -> R:
    """Call an engine method. An outermost call raises Cancelled before it starts if the calls are
    stopped, and after it ends if an interrupt came while it ran. Raises KtestError for each other
    engine error."""
    e = engine()
    if e.ctx.err() is not None:  # a cancel stops each call, also an inner one
        raise Cancelled("the calls are cancelled")
    if _outermost():
        checkpoint()
    with marked():
        try:
            result = fn(*args, **kwargs)
        except KtestError as ex:
            if e.ctx.err() is not None:
                raise Cancelled(f"the calls are cancelled: {ex}") from ex
            raise
        except Exception as ex:
            if e.ctx.err() is not None:
                raise Cancelled(f"the calls are cancelled: {ex}") from ex
            raise KtestError(str(ex)) from ex
    if _outermost():
        checkpoint()
    return result


def operation(fn: Callable[P, R]) -> Callable[P, R]:
    """Make a method with more than one engine call one call: an interrupt lets the whole method
    finish, then raises Cancelled (see interrupt)."""

    @functools.wraps(fn)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        if _outermost():
            checkpoint()
        with marked():
            result = fn(*args, **kwargs)
        if _outermost():
            checkpoint()
        return result

    return wrapper
