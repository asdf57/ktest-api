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
import urllib.parse
import urllib.request
from dataclasses import dataclass

from ktest_api import Duration, Json, KtestError, Node, shell
from ktest_api.scope import Scope


@dataclass(frozen=True)
class OsbEntry:
    """The OSB entry of a node."""

    lom: str  # the LOM address
    raw: Json  # the whole entry


class Osb:
    """A client for the OSB API. Give the settings here. The methods take the node."""

    def __init__(self, url: str, cert: str = "", key: str = "", ca: str = "") -> None:
        """url: the base URL of the API. cert: the client certificate (PEM); it can also hold the key.
        key: the client key (PEM), if it is a separate file. ca: the CA bundle (PEM), if the system CAs
        do not trust the API."""
        self.url = url.rstrip("/")
        self.cert, self.key, self.ca = cert, key, ca

    @Scope.READ
    def entry(self, node: Node, timeout: float = 30) -> OsbEntry:
        """The entry of the node: GET <url>/nodes/<node name>.

        Raises KtestError if the API does not answer, or if the answer is not a JSON object."""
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
            raise KtestError(f"OSB entry of {node.name}: GET {url}: {e}") from e
        if not isinstance(found, dict):
            raise KtestError(f"OSB entry of {node.name}: GET {url}: the answer is not a JSON object")
        raw = Json(found)
        return OsbEntry(lom=raw.str("lom"), raw=raw)

    @Scope.NODE_REBOOT
    def cold_boot(self, node: Node, timeout: Duration = "10m") -> None:
        """Start a cold boot of the node through its LOM: ./ilo_reboot.sh <LOM address>, in the
        directory of the site file. It returns when the script ends. It does not wait for the new boot:
        node.reboot(via=lambda: o.cold_boot(node)) does.

        Raises KtestError if the entry is not available, and CommandFailed if the script fails."""
        shell(f"./ilo_reboot.sh {shlex.quote(self.entry(node).lom)}", timeout=timeout)


__all__ = ["Osb", "OsbEntry"]
