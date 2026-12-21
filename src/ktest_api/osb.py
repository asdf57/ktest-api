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
from dataclasses import dataclass, field
from typing import Any

from ktest_api import Duration, JSONError, Node, NotFound, OsbError, WaitResult, WaitTimeout, _http, _values, seconds
from ktest_api._util import output_state, raw_data
from ktest_api.limits import refuse_write


@dataclass(frozen=True)
class OsbEntry:
    """The OSB entry of a node."""

    lom: str  # the LOM address
    raw: dict[str, Any] | None = field(default=None, compare=False, repr=False)  # the whole entry


class Osb:
    """A client for the OSB API. Give the settings here. The methods take the node."""

    def __init__(
        self, url: str, cert: str = "", key: str = "", ca: str = "", cold_boot_script: str = "./ilo_reboot.sh"
    ) -> None:
        """Keep the settings. The constructor sends no request and reads no file.

        url: the base URL of the API.
        cert: the client certificate (PEM). It can also hold the key.
        key: the client key (PEM), if it is a separate file.
        ca: the CA bundle (PEM), if the system CAs do not trust the API.
        cold_boot_script: the program that cold_boot() runs on this machine.

        Raises:
            TypeError: a value is not a str."""
        self.url = _values.text(url, "url").rstrip("/")
        self.cert, self.key, self.ca = _values.text(cert, "cert"), _values.text(key, "key"), _values.text(ca, "ca")
        self.cold_boot_script = _values.text(cold_boot_script, "cold_boot_script")

    def entry(self, node: Node, timeout: Duration = 30, raw: bool = False) -> OsbEntry | None:
        """The entry of the node: GET <url>/nodes/<node name>.
        raw=True: .raw holds what the source sent. Else .raw is None.

        Returns:
            The OsbEntry, or None if OSB has no entry for the node (HTTP 404).

        Raises:
            OsbError: the API refuses the call with a code other than 404 (.code), or Python cannot read the
                certificate, the key or the CA.
            JSONError: the answer is not a JSON object, or the entry has no lom.
            Unreachable: the API does not answer.
            WaitTimeout: the API does not answer in `timeout`.
            InvalidValue: the timeout is not a duration, or it is negative. No request goes out.
            TypeError: the node is not a Node, the timeout is not a str or a number, or raw is not a bool. No
                request goes out."""
        _values.instance(node, Node, "node")
        limit = seconds(timeout)
        _values.boolean(raw, "raw")
        url = f"{self.url}/nodes/{urllib.parse.quote(node.name)}"
        what = f"OSB entry of {node.name}: GET {url}"
        try:
            context = ssl.create_default_context(cafile=self.ca or None)
            if self.cert:
                context.load_cert_chain(self.cert, self.key or None)
        except (OSError, ssl.SSLError) as e:
            raise OsbError(f"{what}: the certificate, the key or the CA: {e}") from e
        with _http.errors(what, limit, OsbError), _http.client(limit, context) as client:
            response = client.get(url)
            if response.status_code == 404:
                return None
            _http.check(response)
            text = response.text
        try:
            found = json.loads(text)
        except ValueError as e:
            raise JSONError(f"{what}: the answer is not JSON: {e}") from e
        if not isinstance(found, dict):
            raise JSONError(f"{what}: the answer is not a JSON object")
        lom = found.get("lom")
        if not isinstance(lom, str):
            raise JSONError(f"OSB entry of {node.name}: GET {url}: the entry has no lom")
        return OsbEntry(lom=lom, raw=raw_data(raw, found))

    def cold_boot(self, node: Node, timeout: Duration = "10m") -> None:
        """Start a cold boot of the node through its LOM: run cold_boot_script <LOM address> on this machine.
        It returns when the script ends with the code 0. It does not wait for the new boot:
        node.reboot(via=lambda: o.cold_boot(node)) does.

        Raises:
            InvalidValue: the timeout is not a duration, or it is negative. No request goes out, and the script
                does not run.
            TypeError: the node is not a Node, or the timeout is not a str or a number. No request goes out,
                and the script does not run.
            NotFound: OSB has no entry for the node.
            OsbError: the API refuses the call (.code), Python cannot read the certificate, the key or the
                CA, or the script cannot start or fails.
            JSONError: the answer is not a JSON object, or the entry has no lom.
            Unreachable: the API does not answer.
            WaitTimeout: the API does not answer in 30 s, or the script does not end in `timeout`. The state of
                the script timeout is the end of its output, as output_state() gives it.
            Refused: Limits.read_only of the node is True (the first check after the type of the node: the
                limits are on the node). No request goes out, and the script does not run."""
        refuse_write(_values.instance(node, Node, "node").limits, node.name, "cold_boot()")
        limit = seconds(timeout)
        entry = self.entry(node)
        if entry is None:
            raise NotFound(f"cold boot of {node.name}: OSB has no entry for the node")
        cmd = [self.cold_boot_script, entry.lom]
        try:
            done = subprocess.run(cmd, capture_output=True, text=True, timeout=limit, check=False)
        except subprocess.TimeoutExpired as e:
            state = output_state(e.stdout, e.stderr)
            raise WaitTimeout(
                f"cold boot of {node.name}: the end of {shlex.join(cmd)}", WaitResult(False, limit, state)
            ) from e
        except OSError as e:
            raise OsbError(f"cold boot of {node.name}: {shlex.join(cmd)}: {e}") from e
        if done.returncode != 0:
            cause = done.stderr.strip() or done.stdout.strip() or "no output"
            raise OsbError(f"cold boot of {node.name}: {shlex.join(cmd)} exited {done.returncode}: {cause[:500]}")


__all__ = ["Osb", "OsbEntry"]
