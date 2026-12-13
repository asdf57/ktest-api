"""OSB: the inventory API that knows each server's LOM (lights-out management) address.

    from ktest_api.ext.osb import Osb, OsbColdBoot

    Osb(node).entry().lom                  # e.g. "10.0.40.12"
    node.reboot(via=OsbColdBoot())         # a cold boot through the LOM

The API needs a client certificate on this machine. Set:
    KTEST_OSB_URL   the API base URL, e.g. https://osb.example
    KTEST_OSB_CERT  the client certificate (PEM); it can also hold the key
    KTEST_OSB_KEY   the client key (PEM), if it is a separate file
    KTEST_OSB_CA    the CA bundle (PEM), if the system CAs do not trust the API

The entry path (/nodes/<name>) and the cold boot script are placeholders until the real API is
known.
"""

import json
import os
import shlex
import ssl
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import override

from ktest_api import Json, KtestError, Node, RebootMethod, shell
from ktest_api.ext import NodeExtension


@dataclass(frozen=True)
class OsbEntry:
    """A node's OSB entry."""
    lom: str  # the LOM address
    raw: Json  # the whole entry


class Osb(NodeExtension):
    """OSB data for one node."""

    def entry(self, timeout: float = 30) -> OsbEntry:
        """The node's entry: GET <KTEST_OSB_URL>/nodes/<node name>.

        Raises KtestError if KTEST_OSB_URL is not set, if the API does not answer, or if the answer
        is not a JSON object."""
        base = os.environ.get("KTEST_OSB_URL", "")
        if not base:
            raise KtestError(f"OSB entry of {self.node.name}: KTEST_OSB_URL is not set")
        url = f"{base.rstrip('/')}/nodes/{urllib.parse.quote(self.node.name)}"
        context = None
        if url.startswith("https:"):
            context = ssl.create_default_context(cafile=os.environ.get("KTEST_OSB_CA") or None)
            cert = os.environ.get("KTEST_OSB_CERT", "")
            if cert:
                context.load_cert_chain(cert, os.environ.get("KTEST_OSB_KEY") or None)
        try:
            with urllib.request.urlopen(url, timeout=timeout, context=context) as response:
                found = json.loads(response.read().decode())
        except (OSError, ValueError) as e:  # URLError and HTTPError are OSErrors; bad JSON is a ValueError
            raise KtestError(f"OSB entry of {self.node.name}: GET {url}: {e}") from e
        if not isinstance(found, dict):
            raise KtestError(f"OSB entry of {self.node.name}: GET {url}: the answer is not a JSON object")
        raw = Json(found)
        return OsbEntry(lom=raw.str("lom"), raw=raw)


class OsbColdBoot(RebootMethod):
    """Reboot method: a cold boot through the node's LOM (./ilo_reboot.sh <LOM address>, in the
    directory of the session)."""

    @override
    def start(self, node: Node) -> None:
        shell(f"./ilo_reboot.sh {shlex.quote(Osb(node).entry().lom)}", timeout="10m")


__all__ = ["Osb", "OsbColdBoot", "OsbEntry"]
