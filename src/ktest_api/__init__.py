"""ktest-api: the nodes and the cluster of a Kubernetes site, from Python.

Kubernetes reaches a cluster through its API. Nodes reaches the hosts of an Ansible inventory over
SSH. A Platform links the two: each node knows its Kubernetes name. ktest-api is a
mechanism with no opinions: it does what the caller asks, records nothing and undoes nothing by
itself. A change returns a Handle; handle.undo() restores the old state. ktest, the test platform,
is one consumer: the `t` of a scenario gives the objects of a Platform.

    import ktest_api

    with ktest_api.Platform(inventory="hosts.yaml", ssh_key="~/.ssh/id_ed25519", kubeconfig="~/.kube/lab") as p:
        node = p.node("worker-1")
        print(node.run("uname -r").stdout)
        demo = p.k8s.create_namespace("demo")      # a Handle
        demo.undo()                         # deletes the namespace again, because this call made it

The objects that ktest-api understands are typed classes (Pod, Sandbox, Interface, Unit, ...).
Raw data (Kubernetes objects, command output from .json(), inventory vars, the .raw field of a
class) is a plain dict. .raw is None unless you pass raw=True; then it holds what the source sent. Read
raw data with .get(), for example k8s.pods(raw=True)[0].raw.get("spec", {}).get("nodeName"), and check
the result.
Output of a command that is not JSON, or that does not have the expected form, raises JSONError.

The log goes to the loggers "ktest_api" and "ktest_api.*" of the logging module. To see it:
logging.basicConfig(level=logging.INFO).
"""

from ._util import Duration, seconds
from ._values import RestartKind, ScaleKind, Table
from .ansible import Ansible, InventoryEntry
from .deb import Dpkg
from .device import Device, DevlinkInfo, DevlinkParam, Mlx, MlxFirmware, MlxParam, Vf, VfCount
from .errors import (
    AnsibleError,
    CommandFailed,
    ConcourseError,
    DebError,
    Error,
    InvalidValue,
    JSONError,
    KubeError,
    KubeNotFound,
    NotFound,
    OsbError,
    Refused,
    RegistryError,
    StatusError,
    Unreachable,
    WaitTimeout,
)
from .journal import KERNEL_PROBLEMS, Journal, JournalBoot, JournalEntry, NodeJournal
from .kernel import Conntrack, KernelModule
from .kubernetes import (
    ContainerUsage,
    Endpoint,
    EndpointPort,
    Event,
    Health,
    HealthCheck,
    InterfaceUsage,
    K8sNode,
    KubeletConfig,
    Kubernetes,
    NodeCondition,
    NodeUsage,
    Pod,
    PodContainer,
    PodUsage,
    ServiceEndpoints,
    ServicePort,
    Taint,
    Toleration,
    Workload,
)
from .limits import Limits
from .net import (
    DnsAnswer,
    DriverInfo,
    Expectation,
    FdbEntry,
    Feature,
    Interface,
    InterfaceStats,
    LinkInfo,
    Neighbor,
    NetNS,
    NextHop,
    NftChain,
    NftRule,
    NftRuleset,
    NftTable,
    ProbeResult,
    Qdisc,
    Route,
    RouteRule,
    Size,
    Socket,
    SocketProcess,
    TcAction,
    TcFilter,
    TcState,
    Vxlan,
)
from .node import (
    Certificate,
    CniConfig,
    Facts,
    FileContent,
    Filesystem,
    InventoryHost,
    KernelCmdline,
    Mount,
    Node,
    NodeGroup,
    Nodes,
    Process,
    SharedConnectionConfig,
)
from .platform import Platform
from .result import Boot, Handle, Items, LogLine, LogText, Result, WaitResult
from .systemd import BootTimeline, Systemd, Unit
from .wait import Wait

__all__ = [
    "Ansible",
    "AnsibleError",
    "Boot",
    "BootTimeline",
    "Certificate",
    "CniConfig",
    "Facts",
    "FdbEntry",
    "KernelCmdline",
    "KernelModule",
    "CommandFailed",
    "ConcourseError",
    "Conntrack",
    "ContainerUsage",
    "DebError",
    "Device",
    "DevlinkInfo",
    "DevlinkParam",
    "DnsAnswer",
    "Dpkg",
    "DriverInfo",
    "Duration",
    "Endpoint",
    "EndpointPort",
    "Error",
    "Event",
    "Expectation",
    "Feature",
    "FileContent",
    "Filesystem",
    "Mount",
    "Handle",
    "Health",
    "HealthCheck",
    "Items",
    "Interface",
    "InterfaceStats",
    "InterfaceUsage",
    "InvalidValue",
    "InventoryEntry",
    "InventoryHost",
    "Journal",
    "JournalBoot",
    "JournalEntry",
    "JSONError",
    "K8sNode",
    "KERNEL_PROBLEMS",
    "KubeError",
    "KubeNotFound",
    "KubeletConfig",
    "Kubernetes",
    "Limits",
    "LogLine",
    "LogText",
    "LinkInfo",
    "Mlx",
    "MlxFirmware",
    "MlxParam",
    "Neighbor",
    "NetNS",
    "NftChain",
    "NftRule",
    "NftRuleset",
    "NftTable",
    "Node",
    "NodeCondition",
    "NodeGroup",
    "NodeJournal",
    "NodeUsage",
    "NotFound",
    "Nodes",
    "SharedConnectionConfig",
    "OsbError",
    "Platform",
    "Pod",
    "PodContainer",
    "PodUsage",
    "ProbeResult",
    "Process",
    "Qdisc",
    "Refused",
    "RegistryError",
    "RestartKind",
    "Result",
    "NextHop",
    "Route",
    "RouteRule",
    "ScaleKind",
    "seconds",
    "ServiceEndpoints",
    "ServicePort",
    "Size",
    "Socket",
    "SocketProcess",
    "StatusError",
    "Systemd",
    "Table",
    "Taint",
    "Toleration",
    "TcAction",
    "TcFilter",
    "TcState",
    "Unit",
    "Unreachable",
    "Vf",
    "VfCount",
    "Vxlan",
    "Wait",
    "WaitResult",
    "WaitTimeout",
    "Workload",
]
