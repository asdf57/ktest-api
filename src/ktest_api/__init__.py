"""ktest-api: the nodes and the cluster of a Kubernetes site, from Python.

A session (connect()) reaches the nodes over SSH and the cluster through its API. Each change has
an undo in a journal, and close() runs the journal. ktest, the test platform, uses the same objects
as the `t` of a scenario.

    import ktest_api

    with ktest_api.connect(nodes=[ktest_api.NodeSpec("worker-1", address="10.0.0.11")],
                           ssh_user="root", ssh_key="~/.ssh/id_ed25519") as p:
        node = p.node("worker-1")
        print(node.run("uname -r").stdout)
        p.k8s.namespace("demo")             # close() deletes it

Data from the platform (Kubernetes objects, command output via .json(), inventory vars) is a Json:
a dict with typed reads along a path - pod.raw.str("spec", "nodeName", default=None). A missing key
or another type raises JSONError with the path, unless a default is given.
"""

from ._api import (
    Boot,
    BootTimeline,
    CommandFailed,
    Duration,
    Handle,
    Hooks,
    Journal,
    JournalEntry,
    Node,
    NodeGroup,
    Platform,
    Pod,
    Process,
    RebootMethod,
    Result,
    Unit,
    WaitResult,
    WaitTimeout,
    seconds,
    shell,
)
from ._current import Cancelled, GuardRefused, KtestError
from ._json import JSON, Json, JSONError, JSONInput, JSONValue
from .engine.site import NodeSpec, Site
from .net import Expectation
from .session import Config, Session, connect, recover

__all__ = [
    "JSON",
    "Boot",
    "BootTimeline",
    "Cancelled",
    "CommandFailed",
    "Config",
    "Duration",
    "Expectation",
    "GuardRefused",
    "Handle",
    "Hooks",
    "JSONError",
    "JSONInput",
    "JSONValue",
    "Journal",
    "JournalEntry",
    "Json",
    "KtestError",
    "Node",
    "NodeGroup",
    "NodeSpec",
    "Platform",
    "Pod",
    "Process",
    "RebootMethod",
    "Result",
    "Session",
    "Site",
    "Unit",
    "WaitResult",
    "WaitTimeout",
    "connect",
    "recover",
    "seconds",
    "shell",
]
