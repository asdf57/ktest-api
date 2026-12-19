"""ktest-api: the nodes and the cluster of a Kubernetes site, from Python.

A Session reaches the nodes over SSH and the cluster through its API. ktest-api is a
mechanism with no opinions: it does what the caller asks, records nothing and undoes nothing by
itself. A change returns a Handle; handle.undo() restores the old state. ktest, the test platform,
is one consumer: it uses the same objects as the `t` of a scenario.

    import ktest_api

    with ktest_api.Session(inventory="hosts.yaml", ssh_key="~/.ssh/id_ed25519") as p:
        node = p.node("worker-1")
        print(node.run("uname -r").stdout)
        demo = p.k8s.namespace("demo")      # a Handle
        demo.undo()                         # deletes the namespace again, because this call made it

Data from the platform (Kubernetes objects, command output from .json(), inventory vars) is a Json.
A Json is a dict with typed reads along a path, for example pod.raw.str("spec", "nodeName",
default=None). A missing key raises JSONError with the path, unless a default is given. A value of
a different type always raises JSONError.

The log goes to the loggers "ktest_api" and "ktest_api.*" of the logging module. To see it:
logging.basicConfig(level=logging.INFO).
"""

from ._api import (
    Boot,
    BootTimeline,
    CommandFailed,
    Duration,
    Handle,
    Journal,
    JournalEntry,
    Node,
    NodeGroup,
    Platform,
    Pod,
    Certificate,
    Filesystem,
    JournalBoot,
    KERNEL_PROBLEMS,
    Process,
    Result,
    Unit,
    WaitResult,
    WaitTimeout,
    seconds,
    shell,
)
from ._current import Cancelled, InvalidValue, KtestError, cancel, in_call, interrupt
from ._json import JSON, Json, JSONError, JSONInput, JSONValue
from .engine.site import SiteError
from ._values import RestartKind, ScaleKind, Table
from .device import Device, Mlx, MlxFirmware, MlxParam, Vf, VfCount
from .net import DriverInfo, Expectation, Feature, Interface, Limit, LinkInfo, ProbeResult
from .session import Session

__all__ = [
    "JSON",
    "Boot",
    "BootTimeline",
    "Cancelled",
    "Certificate",
    "CommandFailed",
    "Device",
    "DriverInfo",
    "Duration",
    "Expectation",
    "Feature",
    "Filesystem",
    "Handle",
    "Interface",
    "InvalidValue",
    "JSONError",
    "JSONInput",
    "JSONValue",
    "Journal",
    "JournalBoot",
    "JournalEntry",
    "Json",
    "KERNEL_PROBLEMS",
    "KtestError",
    "Limit",
    "LinkInfo",
    "Mlx",
    "MlxFirmware",
    "MlxParam",
    "Node",
    "NodeGroup",
    "Platform",
    "Pod",
    "ProbeResult",
    "Process",
    "RestartKind",
    "Result",
    "ScaleKind",
    "Session",
    "SiteError",
    "Table",
    "Unit",
    "Vf",
    "VfCount",
    "WaitResult",
    "WaitTimeout",
    "cancel",
    "in_call",
    "interrupt",
    "seconds",
    "shell",
]
