"""The HTTP part of the clients of other systems (registry, deb, concourse, osb): a new httpx client, and
the change of an httpx error to an error of ktest-api. The change is in one place, so each client
gives the same errors."""

import contextlib
import ssl
import time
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
    """Check the status of an answer. It reads the body of an error answer first, so that errors() can put
    the cause in the message. Returns nothing.

    Raises httpx.HTTPStatusError if the answer is not a success (2xx)."""
    if not response.is_success:
        response.read()
        response.raise_for_status()


@contextlib.contextmanager
def errors(what: str, refused: Callable[[str, int], Error]) -> Generator[None]:
    """In the block, change each httpx error to an error of ktest-api, with `from e`. Other exceptions
    go through. Yields once and returns nothing.

    Raises:
        The error of refused(): the answer is not a success (check()). The error has the HTTP status
            and at most 300 characters of the body.
        The error of refused() with the code 0: the answer has a wrong form, for example a bad content
            encoding or too many redirects.
        WaitTimeout: an answer or a part of it does not come in time. Its result has the elapsed
            seconds and the state: the text of the cause, as the Kubernetes client gives it.
        Unreachable: the connection fails or breaks (connection, DNS, TLS, protocol)."""
    start = time.monotonic()
    try:
        yield
    except httpx.HTTPStatusError as e:
        res = e.response
        body = res.text[:300].strip() or "no message"
        raise refused(f"{what}: {res.status_code} {res.reason_phrase}: {body}", res.status_code) from e
    except httpx.TimeoutException as e:
        raise WaitTimeout(f"{what}: an answer", WaitResult(False, time.monotonic() - start, _cause(e))) from e
    except httpx.TransportError as e:
        raise Unreachable(f"{what}: {_cause(e)}") from e
    except (httpx.HTTPError, httpx.InvalidURL, httpx.StreamError, httpx.CookieConflict, UnicodeEncodeError) as e:
        raise refused(f"{what}: {_cause(e)}", 0) from e


def _cause(e: Exception) -> str:
    """Returns the text of the exception, or its class name if the text is empty. Raises nothing."""
    return str(e) or type(e).__name__
