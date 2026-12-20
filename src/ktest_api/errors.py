"""The exceptions of ktest-api. Each one is a subclass of Error, so `except ktest_api.Error` catches each
failure of ktest-api and nothing else.

Ctrl-C raises KeyboardInterrupt, as in any Python program. A running call stops at once: its child
processes are killed, and its `with` and `finally` blocks run."""

import json
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .result import Result, WaitResult


class Error(Exception):
    """A call of ktest-api failed."""


class InvalidValue(Error, ValueError):
    """A method refuses a value before it sends anything: for example a unit name with a space."""


class CommandFailed(Error):
    """A node command exits with a code other than 0, and check=True. .result holds rc, stdout and stderr."""

    def __init__(self, node: str, cmd: str, result: "Result") -> None:
        cause = result.stderr.strip() or result.stdout.strip() or "no output"  # mstflint writes errors to stdout
        super().__init__(f"{node}: `{cmd}` exited {result.rc}: {cause[:500]}")
        self.result = result


class WaitTimeout(Error, TimeoutError):
    """A wait runs out of time. .result.state holds the last state that the wait saw."""

    def __init__(self, what: str, result: "WaitResult") -> None:
        super().__init__(
            f"{what} not reached after {result.elapsed:.0f}s; last state: {json.dumps(result.state)[:1000]}"
        )
        self.result = result


class JSONError(Error, LookupError):
    """A text is not JSON, or it does not have the form that the parser expects."""


class KubeError(Error):
    """A Kubernetes API call failed."""


class StatusError(KubeError):
    """An error response of the API. str() is the Status message."""

    def __init__(self, code: int, reason: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.reason = reason


class AnsibleError(Error):
    """An Ansible run failed."""


class RegistryError(Error):
    """The registry did not give an image, a manifest or a blob, or the data is not correct.
    `status` is the HTTP status, or 0 if there is no HTTP answer."""

    def __init__(self, message: str, image: str, status: int = 0) -> None:
        super().__init__(message)
        self.image = image
        self.status = status


class DebError(Error):
    """A repository or a package failed: the URL or file, and the cause."""
