"""The container runtime of a node, as crictl shows it: node.cri.

It works with each crictl version from v1.11 to v1.37 (tested), on CRI v1alpha2 and v1. Each method
runs `crictl <command> -o json` with no filter flags (the flags differ between versions) and filters in
Python. It reads only the core fields of the CRI messages: each version prints them. A newer field is
None when the version does not print it. Each object keeps all the output of crictl in `raw`.

A crictl that does not match the runtime (for example crictl v1.23, which speaks only CRI v1alpha2,
with containerd 2, which speaks only v1) fails: the method raises CommandFailed with the message of
crictl. crictl needs root: each method uses sudo.

The times are seconds since the boot of the node, as in node.unit_timeline(). A negative time is
before the boot: for example an exited container of the earlier boot.
"""

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING

from ._current import KtestError
from ._json import Json, JSONValue

if TYPE_CHECKING:
    from ._api import Node, Pod

_SANDBOX_STATES = {0: "ready", 1: "notready"}
_CONTAINER_STATES = {0: "created", 1: "running", 2: "exited", 3: "unknown"}

# The first line of the output: the time now and the uptime, to give the times since the boot.
_CLOCK = "printf '%s %s\\n' \"$(date +%s.%N)\" \"$(cut -d' ' -f1 /proc/uptime)\"; "


@dataclass
class RuntimeVersion:
    crictl: str  # the version of crictl, for example "v1.37.0"
    runtime_name: str  # for example "containerd"
    runtime_version: str
    cri_api_version: str  # "v1alpha2" or "v1"


@dataclass
class Sandbox:
    """A pod as the runtime sees it."""

    id: str
    name: str  # the name of the pod
    namespace: str
    pod_uid: str
    state: str  # "ready" or "notready"
    created: float  # seconds since the boot
    attempt: int  # the number of the sandbox for this pod (0 for the first)
    labels: dict[str, str]
    annotations: dict[str, str]
    runtime_handler: str | None  # None: this crictl version does not show it
    raw: Json


@dataclass
class Container:
    id: str
    name: str  # the name of the container in its pod
    sandbox_id: str
    pod_name: str
    pod_namespace: str
    pod_uid: str
    image: str
    image_ref: str
    state: str  # "created", "running", "exited" or "unknown"
    created: float  # seconds since the boot
    attempt: int  # the restart count of this container in its pod
    labels: dict[str, str]
    annotations: dict[str, str]
    raw: Json


class Cri:
    """The container runtime of the node, through crictl. Make it with node.cri."""

    def __init__(self, node: "Node") -> None:
        self.node = node

    def version(self) -> RuntimeVersion:
        """The versions of crictl, of the runtime and of the CRI API. Raises CommandFailed if crictl
        cannot reach the runtime."""
        out = self.node.run("crictl --version && crictl version", check=True, sudo=True).stdout
        return parse_version(out)

    def sandboxes(self, namespace: str | None = None, state: str | None = None) -> list[Sandbox]:
        """The pod sandboxes on the node, oldest first. namespace and state ("ready", "notready") filter
        them. Raises CommandFailed if crictl fails."""
        boot, out = self._crictl("pods -o json")
        found = parse_sandboxes(out, boot)
        return [s for s in found if namespace in (None, s.namespace) and state in (None, s.state)]

    def sandbox(self, pod: "Pod") -> Sandbox | None:
        """The sandbox of the Kubernetes pod: the ready one, else the newest. None: the runtime has no
        sandbox for the pod."""
        mine = [s for s in self.sandboxes() if s.pod_uid == pod.uid]
        ready = [s for s in mine if s.state == "ready"]
        return (ready or mine)[-1] if mine else None

    def containers(self, pod: "Pod | None" = None, state: str | None = None) -> list[Container]:
        """The containers on the node, also the exited ones, oldest first. pod and state ("created",
        "running", "exited", "unknown") filter them. Raises CommandFailed if crictl fails."""
        boot, out = self._crictl("ps -a -o json")
        found = parse_containers(out, boot)
        return [c for c in found if (pod is None or c.pod_uid == pod.uid) and state in (None, c.state)]

    def _crictl(self, args: str) -> tuple[float, str]:
        """Run crictl with the clock line first. Returns the boot time (seconds since 1970) and the output."""
        out = self.node.run(_CLOCK + "crictl " + args, check=True, sudo=True).stdout
        clock, _, rest = out.partition("\n")
        now, uptime = (float(v) for v in clock.split())
        return now - uptime, rest


def parse_version(out: str) -> RuntimeVersion:
    """The output of `crictl --version && crictl version`."""
    lines = out.splitlines()
    fields = dict(line.split(":", 1) for line in lines[1:] if ":" in line)
    fields = {k.strip(): v.strip() for k, v in fields.items()}
    crictl = lines[0].rsplit(" ", 1)[-1] if lines else ""
    return RuntimeVersion(
        crictl=crictl if crictl.startswith("v") else "v" + crictl,
        runtime_name=fields.get("RuntimeName", ""),
        runtime_version=fields.get("RuntimeVersion", ""),
        cri_api_version=fields.get("RuntimeApiVersion", ""),
    )


def parse_sandboxes(out: str, boot: float) -> list[Sandbox]:
    """The output of `crictl pods -o json`. boot: the boot time of the node, in seconds since 1970."""
    found = []
    for raw in _items(out, "items", "pods"):
        meta = raw.obj("metadata")
        found.append(
            Sandbox(
                id=_id(raw, "pods"),
                name=meta.str("name", default=""),
                namespace=meta.str("namespace", default=""),
                pod_uid=meta.str("uid", default=""),
                state=_state(raw.get("state"), "SANDBOX_", _SANDBOX_STATES),
                created=_since(raw.get("createdAt"), boot),
                attempt=_int(meta.get("attempt")),
                labels=_strings(raw.get("labels")),
                annotations=_strings(raw.get("annotations")),
                runtime_handler=raw.str("runtimeHandler", default=None),
                raw=raw,
            )
        )
    return sorted(found, key=lambda s: s.created)


def parse_containers(out: str, boot: float) -> list[Container]:
    """The output of `crictl ps -a -o json`. boot: the boot time of the node, in seconds since 1970."""
    found = []
    for raw in _items(out, "containers", "ps"):
        labels = _strings(raw.get("labels"))
        found.append(
            Container(
                id=_id(raw, "ps"),
                name=raw.obj("metadata").str("name", default=""),
                sandbox_id=raw.str("podSandboxId", default=""),
                pod_name=labels.get("io.kubernetes.pod.name", ""),
                pod_namespace=labels.get("io.kubernetes.pod.namespace", ""),
                pod_uid=labels.get("io.kubernetes.pod.uid", ""),
                image=raw.obj("image").str("image", default=""),
                image_ref=raw.str("imageRef", default=""),
                state=_state(raw.get("state"), "CONTAINER_", _CONTAINER_STATES),
                created=_since(raw.get("createdAt"), boot),
                attempt=_int(raw.obj("metadata").get("attempt")),
                labels=labels,
                annotations=_strings(raw.get("annotations")),
                raw=raw,
            )
        )
    return sorted(found, key=lambda c: c.created)


def _items(out: str, key: str, command: str) -> list[Json]:
    try:
        data = json.loads(out)
    except ValueError as e:
        raise KtestError(f"crictl {command}: the output is not JSON: {out[:200]!r}") from e
    if not isinstance(data, dict):
        raise KtestError(f"crictl {command}: the output is not a JSON object: {out[:200]!r}")
    return [Json(item) for item in data.get(key) or [] if isinstance(item, dict)]


def _id(raw: Json, command: str) -> str:
    value = raw.str("id", default="")
    if not value:
        raise KtestError(f"crictl {command}: an item has no id: {json.dumps(dict(raw))[:300]}")
    return value


def _state(value: JSONValue, prefix: str, numbers: dict[int, str]) -> str:
    """ "CONTAINER_RUNNING", "RUNNING" or 1 → "running"."""
    if isinstance(value, int):
        return numbers.get(value, "unknown")
    return str(value or "unknown").removeprefix(prefix).lower()


def _int(value: JSONValue) -> int:
    """An int64 of the CRI: a string or a number in the JSON."""
    try:
        return int(value) if isinstance(value, (int, str)) else 0
    except ValueError:
        return 0


def _since(value: JSONValue, boot: float) -> float:
    """Nanoseconds since 1970 → seconds since the boot."""
    return round(_int(value) / 1e9 - boot, 3)


def _strings(value: JSONValue) -> dict[str, str]:
    return {str(k): str(v) for k, v in value.items()} if isinstance(value, dict) else {}
