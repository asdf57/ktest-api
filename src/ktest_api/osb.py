"""A client for OSB: the inventory API that knows the LOM (lights-out management) address of each node.

    from ktest_api import osb

    o = osb.Osb("https://osb.example", cert="client.pem")
    o.entry(node).lom                           # for example "10.0.40.12"
    node.reboot(via=lambda: o.cold_boot(node))  # a cold boot through the LOM, with the boot ID check

The entry path (/nodes/<name>) and the cold boot script are placeholders until the real API is
known (DESIGN.md).
"""

import json
import shlex
import ssl
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

from typing import Any

from ktest_api import Duration, JSONError, Node, NotFound, OsbError, Unreachable, WaitResult, WaitTimeout, seconds


@dataclass(frozen=True)
class OsbEntry:
    """The OSB entry of a node."""

    lom: str  # the LOM address
    raw: dict[str, Any] = field(compare=False, repr=False)  # the whole entry


class Osb:
    """A client for the OSB API. Give the settings here. The methods take the node."""

    def __init__(
        self, url: str, cert: str = "", key: str = "", ca: str = "", cold_boot_script: str = "./ilo_reboot.sh"
    ) -> None:
        """url: the base URL of the API. cert: the client certificate (PEM); it can also hold the key.
        key: the client key (PEM), if it is a separate file. ca: the CA bundle (PEM), if the system CAs
        do not trust the API. cold_boot_script: the program that cold_boot() runs on this machine. The
        constructor sends no request and reads no file. Raises nothing."""
        self.url = url.rstrip("/")
        self.cert, self.key, self.ca = cert, key, ca
        self.cold_boot_script = cold_boot_script

    def entry(self, node: Node, timeout: float = 30) -> OsbEntry | None:
        """The entry of the node: GET <url>/nodes/<node name>.

        Returns:
            The OsbEntry, or None if OSB has no entry for the node (HTTP 404).

        Raises:
            OsbError: the API refuses the call with a code other than 404 (.code), or the certificate, the
                key or the CA cannot be read.
            JSONError: the answer is not a JSON object, or the entry has no lom.
            Unreachable: the API does not answer.
            WaitTimeout: the API does not answer in `timeout`."""
        url = f"{self.url}/nodes/{urllib.parse.quote(node.name)}"
        what = f"OSB entry of {node.name}: GET {url}"
        try:
            context = None
            if url.startswith("https:"):
                context = ssl.create_default_context(cafile=self.ca or None)
                if self.cert:
                    context.load_cert_chain(self.cert, self.key or None)
        except (OSError, ssl.SSLError) as e:
            raise OsbError(f"{what}: the certificate, the key or the CA: {e}") from e
        try:
            with urllib.request.urlopen(url, timeout=timeout, context=context) as response:
                text = response.read().decode(errors="replace")
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            raise OsbError(f"{what}: {e.code} {e.reason}", e.code) from e
        except TimeoutError as e:
            raise WaitTimeout(f"{what}: an answer", WaitResult(False, timeout, str(e))) from e
        except OSError as e:  # URLError is an OSError
            if isinstance(getattr(e, "reason", None), TimeoutError):
                raise WaitTimeout(f"{what}: an answer", WaitResult(False, timeout, str(e))) from e
            raise Unreachable(f"{what}: {e}") from e
        try:
            found = json.loads(text)
        except ValueError as e:
            raise JSONError(f"{what}: the answer is not JSON: {e}") from e
        if not isinstance(found, dict):
            raise JSONError(f"{what}: the answer is not a JSON object")
        lom = found.get("lom")
        if not isinstance(lom, str):
            raise JSONError(f"OSB entry of {node.name}: GET {url}: the entry has no lom")
        return OsbEntry(lom=lom, raw=found)

    def cold_boot(self, node: Node, timeout: Duration = "10m") -> None:
        """Start a cold boot of the node through its LOM: run cold_boot_script <LOM address> on this machine.
        It returns None when the script ends with the code 0. It does not wait for the new boot:
        node.reboot(via=lambda: o.cold_boot(node)) does.

        Raises:
            InvalidValue: the timeout is not a duration. Nothing runs.
            NotFound: OSB has no entry for the node.
            OsbError: the API refuses the call, or the script cannot start or fails.
            JSONError: the answer is not a JSON object, or the entry has no lom.
            Unreachable: the API does not answer.
            WaitTimeout: the API does not answer in time, or the script does not end in `timeout`."""
        entry = self.entry(node)
        if entry is None:
            raise NotFound(f"cold boot of {node.name}: OSB has no entry for the node")
        cmd = [self.cold_boot_script, entry.lom]
        try:
            done = subprocess.run(cmd, capture_output=True, text=True, timeout=seconds(timeout), check=False)
        except subprocess.TimeoutExpired as e:
            raise WaitTimeout(
                f"cold boot of {node.name}: the end of {shlex.join(cmd)}", WaitResult(False, seconds(timeout), None)
            ) from e
        except OSError as e:
            raise OsbError(f"cold boot of {node.name}: {shlex.join(cmd)}: {e}") from e
        if done.returncode != 0:
            cause = done.stderr.strip() or done.stdout.strip() or "no output"
            raise OsbError(f"cold boot of {node.name}: {shlex.join(cmd)} exited {done.returncode}: {cause[:500]}")


__all__ = ["Osb", "OsbEntry"]
