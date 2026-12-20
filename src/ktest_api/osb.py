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
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

from typing import Any

from ktest_api import Duration, Error, JSONError, Node, seconds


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
        do not trust the API. cold_boot_script: the program that cold_boot() runs on this machine."""
        self.url = url.rstrip("/")
        self.cert, self.key, self.ca = cert, key, ca
        self.cold_boot_script = cold_boot_script

    def entry(self, node: Node, timeout: float = 30) -> OsbEntry:
        """The entry of the node: GET <url>/nodes/<node name>.

        Returns:
            The OsbEntry.

        Raises:
            Error: the API does not answer, or the answer is not a JSON object.
            JSONError: the entry has no lom."""
        url = f"{self.url}/nodes/{urllib.parse.quote(node.name)}"
        context = None
        if url.startswith("https:"):
            context = ssl.create_default_context(cafile=self.ca or None)
            if self.cert:
                context.load_cert_chain(self.cert, self.key or None)
        try:
            with urllib.request.urlopen(url, timeout=timeout, context=context) as response:
                found = json.loads(response.read().decode())
        except (OSError, ValueError) as e:  # URLError and HTTPError are OSErrors. Invalid JSON is a ValueError.
            raise Error(f"OSB entry of {node.name}: GET {url}: {e}") from e
        if not isinstance(found, dict):
            raise Error(f"OSB entry of {node.name}: GET {url}: the answer is not a JSON object")
        lom = found.get("lom")
        if not isinstance(lom, str):
            raise JSONError(f"OSB entry of {node.name}: GET {url}: the entry has no lom")
        return OsbEntry(lom=lom, raw=found)

    def cold_boot(self, node: Node, timeout: Duration = "10m") -> None:
        """Start a cold boot of the node through its LOM: run cold_boot_script <LOM address> on this machine.
        It returns when the script ends. It does not wait for the new boot:
        node.reboot(via=lambda: o.cold_boot(node)) does.

        Raises:
            Error: the entry is not available, or the script fails or does not end in `timeout`.
            JSONError: the entry has no lom."""
        cmd = [self.cold_boot_script, self.entry(node).lom]
        try:
            done = subprocess.run(cmd, capture_output=True, text=True, timeout=seconds(timeout), check=False)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise Error(f"cold boot of {node.name}: {shlex.join(cmd)}: {e}") from e
        if done.returncode != 0:
            cause = done.stderr.strip() or done.stdout.strip() or "no output"
            raise Error(f"cold boot of {node.name}: {shlex.join(cmd)} exited {done.returncode}: {cause[:500]}")


__all__ = ["Osb", "OsbEntry"]
