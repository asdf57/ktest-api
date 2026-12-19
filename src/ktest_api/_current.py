"""The exceptions of ktest-api.

Ctrl-C raises KeyboardInterrupt, as in any Python program. A running call stops at once: its child
processes are killed (engine/proc.py), and its `with` and `finally` blocks run."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .result import Result


class KtestError(Exception):
    """A call of ktest-api failed."""


class InvalidValue(KtestError, ValueError):
    """A method refuses a value before it sends anything: for example a unit name with a space."""


class CommandFailed(KtestError):
    """A node command exits with a code other than 0, and check=True."""

    def __init__(self, node: str, cmd: str, result: "Result") -> None:
        cause = result.stderr.strip() or result.stdout.strip() or "no output"  # mstflint writes errors to stdout
        super().__init__(f"{node}: `{cmd}` exited {result.rc}: {cause[:500]}")
        self.result = result
