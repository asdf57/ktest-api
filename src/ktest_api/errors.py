"""The exceptions of ktest-api. Each one is a subclass of Error, so `except ktest_api.Error` catches each
failure of ktest-api and nothing else.

Ctrl-C raises KeyboardInterrupt, as in any Python program. A running call stops at once: ktest-api
kills its child processes, and its `with` and `finally` blocks run."""

import json
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .result import Result, WaitResult


class Error(Exception):
    """A call of ktest-api failed."""


class InvalidValue(Error, ValueError):
    """A method refuses a value before it sends anything: for example a unit name with a space."""


class NotFound(Error):
    """An action cannot do its work because its object does not exist: for example k8s.delete() of an
    object that is not there, or cri.stop() of a container that the runtime does not have. Give
    ignore_not_found=True to the action to skip this case. A question returns None, [] or False for a
    thing that it asks about. It raises NotFound only when the object that you call is gone, for example
    eth.rings() after a delete of the interface."""


class Refused(Error):
    """The Limits of a client refuse the call: a write action with Limits.read_only, a kind that is not
    in Limits.kinds, or a path that the path limits do not allow. The refused request does not go out."""


class Unreachable(Error):
    """A node or a service does not answer: SSH cannot connect to a node, or the Kubernetes API, a
    registry, an apt repository, OSB or Concourse does not answer (connection, DNS or TLS)."""


class CommandFailed(Error):
    """A node command exits with a code other than 0, and check=True. .result holds rc, stdout and stderr."""

    def __init__(self, node: str, cmd: str, result: "Result") -> None:
        """The message has the node, the command, the exit code and the cause: stderr, else stdout, else
        "no output" (at most 500 characters). Raises nothing."""
        cause = result.stderr.strip() or result.stdout.strip() or "no output"  # mstflint writes errors to stdout
        super().__init__(f"{node}: `{cmd}` exited {result.rc}: {cause[:500]}")
        self.result = result


class WaitTimeout(Error, TimeoutError):
    """A call runs out of time. The call is a wait, a reboot, a delete with wait, a node command or an
    API request. .result is a WaitResult. .result.elapsed holds the seconds. .result.state holds the last
    state that the call saw."""

    def __init__(self, what: str, result: "WaitResult") -> None:
        """The message has what the call waited for, the seconds, and the last state as JSON (at most 1000
        characters). Raises nothing."""
        state = json.dumps(result.state, default=str)[:1000]
        super().__init__(f"{what} not reached after {result.elapsed:.0f}s; last state: {state}")
        self.result = result


class JSONError(Error, LookupError):
    """A text is not JSON, or it does not have the form that the parser expects."""


class KubeError(Error):
    """The kubeconfig is not valid, the Kubernetes API does not know the kind, or the API refuses the
    call (StatusError)."""


class StatusError(KubeError):
    """An error answer of the API. str() is the Status message."""

    def __init__(self, code: int, reason: str, message: str) -> None:
        """Keep the HTTP code and the reason of the API. The message is the Status message. Raises
        nothing."""
        super().__init__(message)
        self.code = code
        self.reason = reason


class KubeNotFound(StatusError, NotFound):
    """An error answer of the API with the code 404: the object does not exist. It is a StatusError
    (.code 404, .reason "NotFound") and a NotFound."""


class AnsibleError(Error):
    """An Ansible run failed."""


class RegistryError(Error):
    """The registry refuses to give an image, a manifest or a blob, or the data is not correct.
    `code` is the HTTP status of a refusal, or 0 if there is none."""

    def __init__(self, message: str, image: str, code: int = 0) -> None:
        """Keep the image and the HTTP status of a refusal (0 if there is none). Raises nothing."""
        super().__init__(message)
        self.image = image
        self.code = code


class DebError(Error):
    """An apt repository refuses a file, or a package or an index cannot be read. `code` is the HTTP
    status of a refusal, or 0 if there is none."""

    def __init__(self, message: str, code: int = 0) -> None:
        """Keep the HTTP status of a refusal (0 if there is none). Raises nothing."""
        super().__init__(message)
        self.code = code


class OsbError(Error):
    """The OSB API refuses the call, or the cold boot script fails. `code` is the HTTP status of a
    refusal, or 0 if there is none."""

    def __init__(self, message: str, code: int = 0) -> None:
        """Keep the HTTP status of a refusal (0 if there is none). Raises nothing."""
        super().__init__(message)
        self.code = code


class ConcourseError(Error):
    """Concourse refuses the login or the call, or an answer has a wrong form. `code` is the HTTP status
    of a refusal, or 0 if there is none."""

    def __init__(self, message: str, code: int = 0) -> None:
        """Keep the HTTP status of a refusal (0 if there is none). Raises nothing."""
        super().__init__(message)
        self.code = code
