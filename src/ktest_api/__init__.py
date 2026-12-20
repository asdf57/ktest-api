"""ktest-api: the nodes and the cluster of a Kubernetes site, from Python.

Kubernetes reaches a cluster through its API. Nodes reaches the hosts of an Ansible inventory over
SSH. A Platform links the two: each node knows its Kubernetes name. ktest-api is a
mechanism with no opinions: it does what the caller asks, records nothing and undoes nothing by
itself. A change returns a Handle; handle.undo() restores the old state. ktest, the test platform,
is one consumer: the `t` of a scenario gives the objects of a Platform.

    import ktest_api

    with ktest_api.Platform(inventory="hosts.yaml", ssh_key="~/.ssh/id_ed25519") as p:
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

from ._util import Duration, seconds
from .ansible import Ansible
from .kubernetes import Kubernetes, Pod
from .journal import KERNEL_PROBLEMS, Journal, JournalBoot, JournalEntry, NodeJournal
from .node import Certificate, Filesystem, InventoryHost, Node, NodeGroup, Nodes, Process
from .systemd import BootTimeline, Systemd, Unit
from .result import Boot, Handle, Result, WaitResult, WaitTimeout
from .wait import Wait
from ._current import CommandFailed
from ._current import InvalidValue, Error
from ._json import JSON, Json, JSONError, JSONInput, JSONValue
from ._ansible import AnsibleError
from ._kube import KubeError, StatusError
from ._values import RestartKind, ScaleKind, Table
from .deb import DebError, Dpkg
from .registry import RegistryError
from .device import Device, Mlx, MlxFirmware, MlxParam, Vf, VfCount
from .net import DriverInfo, Expectation, Feature, Interface, Limit, LinkInfo, NetNS, ProbeResult
from .platform import Platform

__all__ = [
    "Ansible",
    "AnsibleError",
    "Boot",
    "BootTimeline",
    "Certificate",
    "CommandFailed",
    "DebError",
    "Device",
    "Dpkg",
    "DriverInfo",
    "Duration",
    "Error",
    "Expectation",
    "Feature",
    "Filesystem",
    "Handle",
    "Interface",
    "InvalidValue",
    "InventoryHost",
    "JSON",
    "JSONError",
    "JSONInput",
    "JSONValue",
    "Journal",
    "JournalBoot",
    "JournalEntry",
    "Json",
    "KERNEL_PROBLEMS",
    "KubeError",
    "Kubernetes",
    "Limit",
    "LinkInfo",
    "Mlx",
    "MlxFirmware",
    "MlxParam",
    "NetNS",
    "Node",
    "NodeGroup",
    "NodeJournal",
    "Nodes",
    "Platform",
    "Pod",
    "ProbeResult",
    "Process",
    "RegistryError",
    "RestartKind",
    "Result",
    "ScaleKind",
    "StatusError",
    "Systemd",
    "Table",
    "Unit",
    "Vf",
    "VfCount",
    "Wait",
    "WaitResult",
    "WaitTimeout",
    "seconds",
]
