"""The HTTP part of the clients of other systems (registry, deb, concourse, osb): a new httpx client, and
the change of an httpx error to an error of ktest-api. The change is in one place, so each client
gives the same errors."""

import contextlib
import ssl
from collections.abc import Callable, Generator

import httpx

from .errors import Error, Unreachable, WaitTimeout
from .result import WaitResult


def client(timeout: float, context: ssl.SSLContext | None = None) -> httpx.Client:
    """Returns a new httpx client. timeout: the seconds for the connection and for each read and write.
    context: the TLS settings; the default trusts the CAs of the system. The client follows redirects.
    Raises nothing."""
    return httpx.Client(timeout=timeout, verify=context or ssl.create_default_context(), follow_redirects=True)


def check(response: httpx.Response) -> None:
    """Raise httpx.HTTPStatusError if the answer is not a success (2xx). It reads the body of an error
    answer first, so that errors() can put the cause in the message."""
    if not response.is_success:
        response.read()
        response.raise_for_status()


@contextlib.contextmanager
def errors(what: str, timeout: float, refused: Callable[[str, int], Error]) -> Generator[None]:
    """In the block, change each httpx error to an error of ktest-api, with `from e`. Other exceptions
    go through. Yields once and returns nothing.

    Raises the error that refused() returns (with the HTTP status, at most 300 characters of the body)
    for an answer that is not a success (check()), and with the code 0 for an answer of a wrong form (a
    bad content encoding, too many redirects); WaitTimeout if an answer or a part of it does not come in
    `timeout`; Unreachable if the connection fails or breaks (connection, DNS, TLS, protocol)."""
    try:
        yield
    except httpx.HTTPStatusError as e:
        res = e.response
        body = res.text[:300].strip() or "no message"
        raise refused(f"{what}: {res.status_code} {res.reason_phrase}: {body}", res.status_code) from e
    except httpx.TimeoutException as e:
        raise WaitTimeout(f"{what}: an answer", WaitResult(False, timeout, _cause(e))) from e
    except httpx.TransportError as e:
        raise Unreachable(f"{what}: {_cause(e)}") from e
    except httpx.HTTPError as e:
        raise refused(f"{what}: {_cause(e)}", 0) from e


def _cause(e: Exception) -> str:
    """Returns the text of the exception, or its class name if the text is empty. Raises nothing."""
    return str(e) or type(e).__name__
