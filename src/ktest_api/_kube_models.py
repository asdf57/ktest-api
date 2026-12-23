"""Typed Kubernetes resource models and parsers for kubernetes.py."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from . import _values
from ._json import api_object, field_dict, field_int, field_list, field_values, json_object
from ._util import raw_data
from .errors import JSONError

# The annotation of a mirror pod that holds the UID of the static pod in the container runtime.
MIRROR = "kubernetes.io/config.mirror"


@dataclass(frozen=True)
class Taint:
    """A taint of a node (spec.taints)."""

    key: str
    value: str
    effect: str  # "NoSchedule", "PreferNoSchedule" or "NoExecute"


@dataclass(frozen=True)
class NodeCondition:
    """A condition of a node (status.conditions)."""

    status: str  # "True", "False" or "Unknown"
    reason: str  # for example "KubeletReady", or ""
    last_transition_time: str  # the time of the last change of status (RFC 3339), or ""


@dataclass(frozen=True)
class K8sNode:
    """A Node object of the Kubernetes API, as `kubectl get node <name> -o yaml` shows it. It has only
    fields that each Kubernetes version since 1.23 has. A field that the kubelet has not reported yet
    has its empty value. raw=True: .raw holds the whole API object. Else .raw is None."""

    name: str  # metadata
    labels: dict[str, str]
    annotations: dict[str, str]
    unschedulable: bool  # spec: the node is cordoned
    taints: list[Taint]
    pod_cidrs: list[str]
    ready: bool  # status: the condition Ready is "True"
    conditions: dict[str, NodeCondition]  # each condition by its type: "Ready", "MemoryPressure", ...
    internal_ip: str  # the first InternalIP, or ""
    addresses: list[str]  # each address: InternalIP, ExternalIP, Hostname
    capacity: dict[str, str]  # {"pods": "110", "cpu": "4", ...}, or {}
    allocatable: dict[str, str]
    boot_id: str  # status.nodeInfo, or ""
    kubelet_version: str
    kernel_version: str
    os_image: str  # for example "Debian GNU/Linux 13 (trixie)", or ""
    container_runtime: str  # for example "containerd://2.3.4"
    raw: dict[str, Any] | None = field(default=None, compare=False, repr=False)  # the whole API object

    @classmethod
    def from_raw(cls, obj: dict[str, Any], raw: bool = False) -> "K8sNode":
        """The node of an API object. A missing field gets its empty value.
        raw=True: .raw holds the API object. Else .raw is None.

        Returns:
            The K8sNode.

        Raises:
            JSONError: a field has a wrong type, for example a condition that is not an object. The
                message names the node and the field."""
        obj, what = api_object(obj, "Node")
        meta, spec = field_dict(obj, what, "metadata"), field_dict(obj, what, "spec")
        info = field_dict(obj, what, "status", "nodeInfo")
        conditions = {
            str(c.get("type")): NodeCondition(
                str(c.get("status") or ""), str(c.get("reason") or ""), str(c.get("lastTransitionTime") or "")
            )
            for c in field_list(obj, what, "status", "conditions")
            if c.get("type")
        }
        ready = conditions.get("Ready")
        addresses = [a for a in field_list(obj, what, "status", "addresses") if a.get("address")]
        cidrs = field_values(obj, what, "spec", "podCIDRs") or ([spec["podCIDR"]] if spec.get("podCIDR") else [])
        return cls(
            name=str(meta.get("name") or ""),
            labels={str(k): str(v) for k, v in field_dict(obj, what, "metadata", "labels").items()},
            annotations={str(k): str(v) for k, v in field_dict(obj, what, "metadata", "annotations").items()},
            unschedulable=bool(spec.get("unschedulable")),
            taints=[
                Taint(str(t.get("key") or ""), str(t.get("value") or ""), str(t.get("effect") or ""))
                for t in field_list(obj, what, "spec", "taints")
            ],
            pod_cidrs=[str(c) for c in cidrs],
            ready=ready is not None and ready.status == "True",
            conditions=conditions,
            internal_ip=next((str(a.get("address")) for a in addresses if a.get("type") == "InternalIP"), ""),
            addresses=[str(a.get("address")) for a in addresses],
            capacity={str(k): str(v) for k, v in field_dict(obj, what, "status", "capacity").items()},
            allocatable={str(k): str(v) for k, v in field_dict(obj, what, "status", "allocatable").items()},
            boot_id=str(info.get("bootID") or ""),
            kubelet_version=str(info.get("kubeletVersion") or ""),
            kernel_version=str(info.get("kernelVersion") or ""),
            os_image=str(info.get("osImage") or ""),
            container_runtime=str(info.get("containerRuntimeVersion") or ""),
            raw=raw_data(raw, obj),
        )

    def to_json(self) -> dict[str, Any]:
        """The fields that a wait shows as its last state, without raw.

        Returns:
            A dict of the fields.

        Raises:
            Nothing."""
        return {"ready": self.ready, "boot_id": self.boot_id, "unschedulable": self.unschedulable}


@dataclass(frozen=True)
class ContainerUsage:
    """The resource use of one container, from the stats summary of the kubelet."""

    name: str
    cpu_cores: float | None  # usageNanoCores / 1e9; None: the kubelet has no value yet
    memory_bytes: int | None  # the working set (workingSetBytes); None: the kubelet has no value yet


@dataclass(frozen=True)
class PodUsage:
    """The resource use of one pod and of its containers, from the stats summary of the kubelet."""

    namespace: str
    name: str
    cpu_cores: float | None  # None: the kubelet has no value yet
    memory_bytes: int | None  # the working set; None: the kubelet has no value yet
    containers: list[ContainerUsage]


@dataclass(frozen=True)
class InterfaceUsage:
    """The bytes that one network interface of a node received and sent, from the stats summary."""

    name: str
    rx_bytes: int | None
    tx_bytes: int | None


@dataclass(frozen=True)
class NodeUsage:
    """The resource use of a node and of its pods, from the stats summary of the kubelet. The values are
    the last values that the kubelet measured. A value is None when the kubelet has no value yet."""

    node: str
    cpu_cores: float | None  # usageNanoCores / 1e9
    memory_bytes: int | None  # the working set (workingSetBytes), as `kubectl top node` shows it
    fs_used_bytes: int | None  # the root filesystem of the node
    fs_capacity_bytes: int | None
    interfaces: list[InterfaceUsage]  # each interface of the node that the kubelet reports
    pods: list[PodUsage]
    raw: dict[str, Any] | None = field(default=None, compare=False, repr=False)  # the stats summary

    @classmethod
    def from_raw(cls, obj: dict[str, Any], raw: bool = False) -> "NodeUsage":
        """The usage of a stats summary of the kubelet (GET /api/v1/nodes/<node>/proxy/stats/summary).
        raw=True: .raw holds the summary. Else .raw is None.

        Returns:
            The NodeUsage. A missing value is None. A missing list is [].

        Raises:
            JSONError: the summary is not a JSON object, has no node.nodeName, or a field has a wrong type,
                for example a value that is not a number."""
        node = field_dict(json_object(obj, "stats summary"), "stats summary", "node")
        if not isinstance(node.get("nodeName"), str) or not node.get("nodeName"):
            raise JSONError(f"stats summary: no node.nodeName: {str(obj)[:100]!r}")
        what = f"stats summary of {node.get('nodeName') or '?'}"
        return cls(
            node=str(node.get("nodeName") or ""),
            cpu_cores=_cores(node, what),
            memory_bytes=_bytes(node, what, "memory", "workingSetBytes"),
            fs_used_bytes=_bytes(node, what, "fs", "usedBytes"),
            fs_capacity_bytes=_bytes(node, what, "fs", "capacityBytes"),
            interfaces=[
                InterfaceUsage(str(i.get("name") or ""), _bytes(i, what, "rxBytes"), _bytes(i, what, "txBytes"))
                for i in field_list(node, what, "network", "interfaces")
            ],
            pods=[_pod_usage(p, what) for p in field_list(obj, what, "pods")],
            raw=raw_data(raw, obj),
        )


def _pod_usage(pod: dict[str, Any], what: str) -> PodUsage:
    """Returns the PodUsage of one pod of a stats summary. what names the summary in an error. Raises
    JSONError if a field has a wrong type."""
    ref = field_dict(pod, what, "podRef")
    return PodUsage(
        namespace=str(ref.get("namespace") or ""),
        name=str(ref.get("name") or ""),
        cpu_cores=_cores(pod, what),
        memory_bytes=_bytes(pod, what, "memory", "workingSetBytes"),
        containers=[
            ContainerUsage(str(c.get("name") or ""), _cores(c, what), _bytes(c, what, "memory", "workingSetBytes"))
            for c in field_list(pod, what, "containers")
        ],
    )


def _cores(stats: dict[str, Any], what: str) -> float | None:
    """Returns cpu.usageNanoCores of a part of a stats summary as cores, or None if it is missing. Raises
    JSONError if it is not a whole number."""
    nanos = _bytes(stats, what, "cpu", "usageNanoCores")
    return nanos / 1e9 if nanos is not None else None


def _bytes(stats: dict[str, Any], what: str, *path: str) -> int | None:
    """Returns the count at the path of a part of a stats summary, or None if it is missing. Raises
    JSONError if a part of the path is not an object, or the value is not a whole number."""
    value = field_dict(stats, what, *path[:-1]).get(path[-1])
    return field_int(value, what, ".".join(path)) if value is not None else None


@dataclass(frozen=True)
class HealthCheck:
    """One check of a health endpoint of the API server, for example "etcd" of readyz."""

    endpoint: str  # "readyz" or "livez"
    name: str  # for example "etcd" or "poststarthook/rbac/bootstrap-roles"
    ok: bool
    reason: str  # the text after "failed: " ("reason withheld" for most checks); "" if the check passes


@dataclass(frozen=True)
class Health:
    """The health of the API server: the answers of GET /readyz?verbose and GET /livez?verbose."""

    ready: bool  # readyz answers 200: the API server serves requests
    live: bool  # livez answers 200: the API server does not need a restart
    checks: list[HealthCheck]  # the checks of readyz, then the checks of livez, in the order of the API
    raw: dict[str, str] | None = field(default=None, compare=False, repr=False)  # {"readyz": text, "livez": text}

    @classmethod
    def from_raw(cls, ready: bool, readyz: str, live: bool, livez: str, raw: bool = False) -> "Health":
        """The health of the answers of readyz and livez. ready and live tell if the endpoint answered 200.
        A line of a check has the form "[+]name ok" or "[-]name failed: reason". The method skips other lines.
        raw=True: .raw holds the two texts. Else .raw is None.

        Returns:
            The Health.

        Raises:
            JSONError: a line that starts with "[+]" or "[-]" has a wrong form.
            TypeError: ready, live or raw is not a bool."""
        _values.boolean(ready, "ready")
        _values.boolean(live, "live")
        checks = _health_checks("readyz", readyz) + _health_checks("livez", livez)
        return cls(ready, live, checks, raw=raw_data(raw, {"readyz": readyz, "livez": livez}))


def _health_checks(endpoint: str, text: str) -> list[HealthCheck]:
    """Returns the checks in the verbose answer of a health endpoint. Raises JSONError if a line that starts
    with "[+]" or "[-]" has a wrong form."""
    found = []
    for line in text.splitlines():
        if not line.startswith(("[+]", "[-]")):
            continue
        name, _, rest = line[3:].partition(" ")
        if not name or not rest:
            raise JSONError(f"GET /{endpoint}?verbose: a check line of a wrong form: {line[:100]!r}")
        ok = line.startswith("[+]")
        found.append(HealthCheck(endpoint, name, ok, "" if ok else rest.removeprefix("failed:").strip()))
    return found


@dataclass(frozen=True)
class KubeletConfig:
    """The configuration that the kubelet of a node uses now (GET /api/v1/nodes/<node>/proxy/configz). It
    has the fields that a diagnosis reads first. A field that the kubelet does not send has its empty value:
    "", None, [] or {}. raw=True: .raw holds all the fields of the kubelet. Else .raw is None."""

    node: str
    cgroup_driver: str  # "systemd" or "cgroupfs"
    cgroup_root: str
    max_pods: int | None
    pod_pids_limit: int | None  # -1: no limit
    eviction_hard: dict[str, str]  # for example {"memory.available": "100Mi"}
    eviction_soft: dict[str, str]
    kube_reserved: dict[str, str]  # for example {"cpu": "100m"}
    system_reserved: dict[str, str]
    enforce_node_allocatable: list[str]  # for example ["pods"]
    container_log_max_size: str  # for example "10Mi"
    container_log_max_files: int | None
    serialize_image_pulls: bool | None
    max_parallel_image_pulls: int | None
    cluster_dns: list[str]
    cluster_domain: str
    feature_gates: dict[str, bool]
    fail_swap_on: bool | None
    cpu_manager_policy: str
    memory_manager_policy: str
    topology_manager_policy: str
    resolv_conf: str
    static_pod_path: str
    container_runtime_endpoint: str  # "" before Kubernetes 1.27: then it is a flag of the kubelet
    image_gc_high_threshold_percent: int | None
    image_gc_low_threshold_percent: int | None
    shutdown_grace_period: str  # for example "0s"
    shutdown_grace_period_critical_pods: str
    runtime_request_timeout: str
    node_status_update_frequency: str
    kube_api_qps: int | None
    kube_api_burst: int | None
    raw: dict[str, Any] | None = field(default=None, compare=False, repr=False)  # the answer of configz

    @classmethod
    def from_raw(cls, node: str, obj: dict[str, Any], raw: bool = False) -> "KubeletConfig":
        """The configuration in the answer of configz of the kubelet of node: {"kubeletconfig": {...}}.
        raw=True: .raw holds the answer. Else .raw is None.

        Returns:
            The KubeletConfig. A missing field has its empty value.

        Raises:
            JSONError: the answer is not a JSON object, or a field has a wrong type, for example a maxPods
                that is not a number."""
        what = f"configz of the kubelet of {node}"
        c = field_dict(json_object(obj, what), what, "kubeletconfig")
        return cls(
            node=node,
            cgroup_driver=str(c.get("cgroupDriver") or ""),
            cgroup_root=str(c.get("cgroupRoot") or ""),
            max_pods=_config_int(c, "maxPods", what),
            pod_pids_limit=_config_int(c, "podPidsLimit", what),
            eviction_hard=_config_strings(c, "evictionHard", what),
            eviction_soft=_config_strings(c, "evictionSoft", what),
            kube_reserved=_config_strings(c, "kubeReserved", what),
            system_reserved=_config_strings(c, "systemReserved", what),
            enforce_node_allocatable=[str(v) for v in field_values(c, what, "enforceNodeAllocatable")],
            container_log_max_size=str(c.get("containerLogMaxSize") or ""),
            container_log_max_files=_config_int(c, "containerLogMaxFiles", what),
            serialize_image_pulls=_config_bool(c, "serializeImagePulls", what),
            max_parallel_image_pulls=_config_int(c, "maxParallelImagePulls", what),
            cluster_dns=[str(v) for v in field_values(c, what, "clusterDNS")],
            cluster_domain=str(c.get("clusterDomain") or ""),
            feature_gates=_feature_gates(c, what),
            fail_swap_on=_config_bool(c, "failSwapOn", what),
            cpu_manager_policy=str(c.get("cpuManagerPolicy") or ""),
            memory_manager_policy=str(c.get("memoryManagerPolicy") or ""),
            topology_manager_policy=str(c.get("topologyManagerPolicy") or ""),
            resolv_conf=str(c.get("resolvConf") or ""),
            static_pod_path=str(c.get("staticPodPath") or ""),
            container_runtime_endpoint=str(c.get("containerRuntimeEndpoint") or ""),
            image_gc_high_threshold_percent=_config_int(c, "imageGCHighThresholdPercent", what),
            image_gc_low_threshold_percent=_config_int(c, "imageGCLowThresholdPercent", what),
            shutdown_grace_period=str(c.get("shutdownGracePeriod") or ""),
            shutdown_grace_period_critical_pods=str(c.get("shutdownGracePeriodCriticalPods") or ""),
            runtime_request_timeout=str(c.get("runtimeRequestTimeout") or ""),
            node_status_update_frequency=str(c.get("nodeStatusUpdateFrequency") or ""),
            kube_api_qps=_config_int(c, "kubeAPIQPS", what),
            kube_api_burst=_config_int(c, "kubeAPIBurst", what),
            raw=raw_data(raw, obj),
        )


def _config_int(config: dict[str, Any], key: str, what: str) -> int | None:
    """Returns the number at key of a kubelet configuration, or None if it is missing. Raises JSONError if
    it is not a whole number."""
    value = config.get(key)
    return field_int(value, what, key) if value is not None else None


def _config_bool(config: dict[str, Any], key: str, what: str) -> bool | None:
    """Returns the bool at key of a kubelet configuration, or None if it is missing. Raises JSONError if it
    is not a bool."""
    value = config.get(key)
    if value is not None and not isinstance(value, bool):
        raise JSONError(f"{what}: {key} is not a bool: {str(value)[:100]!r}")
    return value


def _feature_gates(config: dict[str, Any], what: str) -> dict[str, bool]:
    """Returns the featureGates of a kubelet configuration, or {} if it is missing. Raises JSONError if it is
    not an object, or a value is not a bool."""
    gates = field_dict(config, what, "featureGates")
    found: dict[str, bool] = {}
    for k, v in gates.items():
        if not isinstance(v, bool):
            raise JSONError(f"{what}: featureGates.{k} is not a bool: {str(v)[:100]!r}")
        found[str(k)] = v
    return found


def _config_strings(config: dict[str, Any], key: str, what: str) -> dict[str, str]:
    """Returns the object at key of a kubelet configuration with its values as text, or {} if it is missing.
    Raises JSONError if it is not an object."""
    return {str(k): str(v) for k, v in field_dict(config, what, key).items()}


@dataclass(frozen=True)
class ServicePort:
    """A port of a Service."""

    name: str  # "" for the one port of a Service
    protocol: str  # "TCP", "UDP" or "SCTP"
    port: int
    target_port: str  # the port of the pods: a number or the name of a port, as text; "" if not set
    node_port: int | None  # None: the port has no node port


@dataclass(frozen=True)
class EndpointPort:
    """A port of the endpoints of an EndpointSlice."""

    name: str
    protocol: str
    port: int | None  # None: the slice does not set the port


@dataclass(frozen=True)
class Endpoint:
    """One address of an EndpointSlice of a Service, with its conditions. The conditions follow the API:
    a missing ready or serving is True, a missing terminating is False."""

    ip: str
    ready: bool
    serving: bool
    terminating: bool
    node: str  # nodeName; "" if the slice does not tell it
    pod: str  # the name of the pod (targetRef of the kind Pod); "" for another target
    ports: list[EndpointPort]  # the ports of the slice of this endpoint


@dataclass(frozen=True)
class ServiceEndpoints:
    """A Service and the endpoints of its EndpointSlices (discovery.k8s.io/v1)."""

    namespace: str
    name: str
    type: str  # "ClusterIP", "NodePort", "LoadBalancer" or "ExternalName"
    cluster_ip: str  # "None" for a headless Service; "" if not set
    ports: list[ServicePort]
    selector: dict[str, str]  # {} for a Service with no selector
    endpoints: list[Endpoint]  # in the order of the slices and of their addresses
    raw: dict[str, Any] | None = field(
        default=None, compare=False, repr=False
    )  # {"service": ..., "endpointslices": [...]}

    @classmethod
    def from_raw(
        cls, service: dict[str, Any], slices: Sequence[dict[str, Any]], raw: bool = False
    ) -> "ServiceEndpoints":
        """The Service and its EndpointSlices, as the API sends them.
        raw=True: .raw holds {"service": <the Service>, "endpointslices": [<each slice>]}. Else .raw is None.

        Returns:
            The ServiceEndpoints. A missing field gets its empty value.

        Raises:
            JSONError: a field has a wrong type, for example a port that is not a number."""
        service, what = api_object(service, "Service")
        meta, spec = field_dict(service, what, "metadata"), field_dict(service, what, "spec")
        return cls(
            namespace=str(meta.get("namespace") or ""),
            name=str(meta.get("name") or ""),
            type=str(spec.get("type") or ""),
            cluster_ip=str(spec.get("clusterIP") or ""),
            ports=[
                ServicePort(
                    name=str(p.get("name") or ""),
                    protocol=str(p.get("protocol") or ""),
                    port=field_int(p.get("port"), what, "port"),
                    target_port=str(p.get("targetPort") or ""),
                    node_port=(
                        field_int(p.get("nodePort"), what, "nodePort") if p.get("nodePort") is not None else None
                    ),
                )
                for p in field_list(service, what, "spec", "ports")
            ],
            selector={str(k): str(v) for k, v in field_dict(service, what, "spec", "selector").items()},
            endpoints=[e for s in slices for e in _slice_endpoints(s)],
            raw=raw_data(raw, {"service": service, "endpointslices": list(slices)}),
        )


def _slice_endpoints(obj: dict[str, Any]) -> list[Endpoint]:
    """Returns one Endpoint for each address of an EndpointSlice. Raises JSONError if a field has a wrong
    type."""
    obj, what = api_object(obj, "EndpointSlice")
    ports = [
        EndpointPort(
            str(p.get("name") or ""),
            str(p.get("protocol") or ""),
            field_int(p.get("port"), what, "port") if p.get("port") is not None else None,
        )
        for p in field_list(obj, what, "ports")
    ]
    found = []
    for e in field_list(obj, what, "endpoints"):
        conditions = field_dict(e, what, "conditions")
        ready = conditions.get("ready") is not False
        target = field_dict(e, what, "targetRef")
        for address in field_values(e, what, "addresses"):
            found.append(
                Endpoint(
                    ip=str(address),
                    ready=ready,
                    serving=ready if conditions.get("serving") is None else conditions.get("serving") is True,
                    terminating=conditions.get("terminating") is True,
                    node=str(e.get("nodeName") or ""),
                    pod=str(target.get("name") or "") if target.get("kind") == "Pod" else "",
                    ports=ports,
                )
            )
    return found


@dataclass(frozen=True)
class Workload:
    """A Deployment, StatefulSet or DaemonSet as the API shows it: the pod counts of its rollout. A count
    that the controller has not reported yet is 0."""

    kind: str  # "Deployment", "StatefulSet" or "DaemonSet"
    namespace: str
    name: str
    desired: int  # spec.replicas, or desiredNumberScheduled for a DaemonSet
    ready: int
    updated: int  # the pods of the newest template
    available: int
    generation: int  # metadata.generation: the version of the spec
    observed_generation: int  # status.observedGeneration: the spec version that the controller has seen
    node_selector: dict[str, str]  # spec.template.spec.nodeSelector: the nodes of its pods; {} if none
    raw: dict[str, Any] | None = field(default=None, compare=False, repr=False)  # the API object

    @property
    def rolled_out(self) -> bool:
        """The controller has seen the newest spec, and each desired pod is updated, ready and available.

        Returns:
            True if the rollout is complete.

        Raises:
            Nothing."""
        counts = (self.ready, self.updated, self.available)
        return self.observed_generation >= self.generation and all(c == self.desired for c in counts)

    @classmethod
    def from_raw(cls, obj: dict[str, Any], raw: bool = False) -> "Workload":
        """The workload of an API object. A missing field gets its empty value. A Deployment or a
        StatefulSet without spec.replicas has desired 1, as in Kubernetes.
        raw=True: .raw holds the API object. Else .raw is None.

        Returns:
            The Workload.

        Raises:
            JSONError: a field has a wrong type, for example a count that is not a number. The message
                names the workload and the field."""
        obj, what = api_object(obj, "workload")
        meta, spec = field_dict(obj, what, "metadata"), field_dict(obj, what, "spec")
        status = field_dict(obj, what, "status")
        kind = str(obj.get("kind") or "")
        if kind == "DaemonSet":
            keys = ("desiredNumberScheduled", "numberReady", "updatedNumberScheduled", "numberAvailable")
            desired = field_int(status.get(keys[0]), what, f"status.{keys[0]}")
        else:
            keys = ("replicas", "readyReplicas", "updatedReplicas", "availableReplicas")
            desired = field_int(spec.get("replicas"), what, "spec.replicas", default=1)
        return cls(
            kind=kind,
            namespace=str(meta.get("namespace") or ""),
            name=str(meta.get("name") or ""),
            desired=desired,
            ready=field_int(status.get(keys[1]), what, f"status.{keys[1]}"),
            updated=field_int(status.get(keys[2]), what, f"status.{keys[2]}"),
            available=field_int(status.get(keys[3]), what, f"status.{keys[3]}"),
            generation=field_int(meta.get("generation"), what, "metadata.generation"),
            observed_generation=field_int(status.get("observedGeneration"), what, "status.observedGeneration"),
            node_selector={
                str(k): str(v) for k, v in field_dict(spec, what, "template", "spec", "nodeSelector").items()
            },
            raw=raw_data(raw, obj),
        )


@dataclass(frozen=True)
class Event:
    """A Kubernetes event: why a pod does not start, is killed or restarts."""

    time: str  # the last time, as the API gives it (RFC 3339, UTC); "" only if the event has no time
    type: str  # "Normal" or "Warning"
    reason: str  # for example "BackOff", "FailedScheduling", "Killing"
    kind: str  # the kind of the object of the event, for example "Pod"
    namespace: str
    name: str  # the name of the object of the event
    message: str
    count: int  # 1 if the API gives no count
    raw: dict[str, Any] | None = field(default=None, compare=False, repr=False)  # the API object

    @classmethod
    def from_raw(cls, obj: dict[str, Any], raw: bool = False) -> "Event":
        """The event of an API object. A missing field gets its empty value. An event of the
        events.k8s.io/v1 API (for example of the scheduler) has no lastTimestamp and no count. If it
        repeats, it has them in series.
        - The time is lastTimestamp, else series.lastObservedTime, else eventTime, else
          metadata.creationTimestamp.
        - The count is count, else series.count, else 1.
        raw=True: .raw holds the API object. Else .raw is None.

        Returns:
            The Event.

        Raises:
            JSONError: a field has a wrong type, for example a count that is not a number. The message
                names the event and the field."""
        obj, what = api_object(obj, "Event")
        involved = field_dict(obj, what, "involvedObject")
        created = field_dict(obj, what, "metadata").get("creationTimestamp")
        series = field_dict(obj, what, "series")
        when = obj.get("lastTimestamp") or series.get("lastObservedTime") or obj.get("eventTime") or created
        raw_count = obj.get("count") if obj.get("count") is not None else series.get("count")
        count = field_int(raw_count, what, "count", default=1)
        if count == 0:
            count = 1
        return cls(
            time=str(when or ""),
            type=str(obj.get("type") or ""),
            reason=str(obj.get("reason") or ""),
            kind=str(involved.get("kind") or ""),
            namespace=str(involved.get("namespace") or ""),
            name=str(involved.get("name") or ""),
            message=str(obj.get("message") or ""),
            count=count,
            raw=raw_data(raw, obj),
        )


@dataclass(frozen=True)
class Toleration:
    """A toleration of a pod (spec.tolerations): the pod can run on a node with a matching taint."""

    key: str  # "" matches each key (with the operator Exists)
    operator: str  # "Equal" or "Exists"; "Equal" if the API has none (the default of Kubernetes)
    value: str
    effect: str  # "NoSchedule", "PreferNoSchedule" or "NoExecute"; "" matches each effect
    seconds: int | None  # tolerationSeconds: the time on a node with a NoExecute taint; None: no limit


@dataclass(frozen=True)
class PodContainer:
    """A container of a pod: its spec (the image, the requests and the limits) and its status, joined by the
    name. The times are RFC 3339 text. A quantity is the text of the API ("100m", "50Mi"), or None if the
    spec has none."""

    name: str
    init: bool  # an init container (spec.initContainers)
    image: str  # the image of the spec; the image of the status if the spec has none
    ready: bool
    restarts: int
    state: str  # "running", "waiting" or "terminated"; "" if the container has no status yet
    reason: str  # the reason of a waiting or terminated state, for example "CrashLoopBackOff", or ""
    exit_code: int | None  # the exit code of a terminated state, else None
    last_reason: str  # the reason of the last terminated state (lastState), for example "OOMKilled", or ""
    last_exit_code: int | None  # the exit code of the last terminated state, or None
    last_finished_at: str  # the end of the last terminated state, or ""
    cpu_request: str | None
    cpu_limit: str | None
    memory_request: str | None
    memory_limit: str | None


def _owner(meta: dict[str, Any], what: str) -> str | None:
    """Returns the controller owner of an object as "Kind/name", or None if it has none. Raises JSONError if
    ownerReferences is not a list of objects."""
    for ref in field_list(meta, what, "ownerReferences"):
        if ref.get("controller") is True:
            return f"{ref.get('kind') or ''}/{ref.get('name') or ''}"
    return None


def _toleration(t: dict[str, Any], what: str) -> Toleration:
    """Returns one toleration of a pod spec. Raises JSONError if tolerationSeconds is not a whole number."""
    limit = t.get("tolerationSeconds")
    return Toleration(
        key=str(t.get("key") or ""),
        operator=str(t.get("operator") or "Equal"),
        value=str(t.get("value") or ""),
        effect=str(t.get("effect") or ""),
        seconds=None if limit is None else field_int(limit, what, "tolerationSeconds"),
    )


def _quantity(resources: dict[str, Any], kind: str, name: str, what: str) -> str | None:
    """Returns the quantity of a resource of a container ("requests" or "limits"), or None. Raises JSONError
    if requests or limits is not an object."""
    value = field_dict(resources, what, kind).get(name)
    return None if value is None else str(value)


def _container(spec: dict[str, Any], status: dict[str, Any], init: bool, what: str) -> PodContainer:
    """Returns the container of its spec and its status ({} if it has none). Raises JSONError if a field has a
    wrong type."""
    states = field_dict(status, what, "state")
    state = next((k for k in ("running", "waiting", "terminated") if isinstance(states.get(k), dict)), "")
    now = field_dict(states, what, state) if state else {}
    last = field_dict(status, what, "lastState", "terminated")
    resources = field_dict(spec, what, "resources")
    return PodContainer(
        name=str(spec.get("name") or ""),
        init=init,
        image=str(spec.get("image") or status.get("image") or ""),
        ready=status.get("ready") is True,
        restarts=field_int(status.get("restartCount"), what, "restartCount"),
        state=state,
        reason=str(now.get("reason") or ""),
        exit_code=field_int(now.get("exitCode"), what, "exitCode") if state == "terminated" else None,
        last_reason=str(last.get("reason") or ""),
        last_exit_code=field_int(last.get("exitCode"), what, "exitCode") if last else None,
        last_finished_at=str(last.get("finishedAt") or ""),
        cpu_request=_quantity(resources, "requests", "cpu", what),
        cpu_limit=_quantity(resources, "limits", "cpu", what),
        memory_request=_quantity(resources, "requests", "memory", what),
        memory_limit=_quantity(resources, "limits", "memory", what),
    )


# The containers of a pod: the init containers first. (init, the list of the spec, the list of the status)
_CONTAINER_LISTS = ((True, "initContainers", "initContainerStatuses"), (False, "containers", "containerStatuses"))


def _containers(obj: dict[str, Any], what: str) -> list[PodContainer]:
    """Returns the init containers, then the containers, of a pod. Raises JSONError if a field has a wrong
    type."""
    found: list[PodContainer] = []
    for init, specs, statuses in _CONTAINER_LISTS:
        by_name = {s.get("name"): s for s in field_list(obj, what, "status", statuses)}
        found += [
            _container(c, by_name.get(c.get("name"), {}), init, what) for c in field_list(obj, what, "spec", specs)
        ]
    return found


def _unschedulable(obj: dict[str, Any], what: str) -> str | None:
    """Returns the message of the condition PodScheduled if its status is False, else None. Raises JSONError if
    a condition is not an object."""
    for c in field_list(obj, what, "status", "conditions"):
        if c.get("type") == "PodScheduled" and c.get("status") == "False":
            return str(c.get("message") or c.get("reason") or "")
    return None


@dataclass(frozen=True)
class Pod:
    """A pod as the API reports it. Platform.pod_netns(pod) is its network namespace, on its node."""

    namespace: str
    name: str
    uid: str
    node: str | None
    phase: str
    state: str  # as the STATUS column of kubectl
    # True if each container (not init) is ready; False before the pod has container statuses
    ready: bool
    restarts: int
    deleting: bool
    ips: list[str]  # status.podIPs: the IP addresses of the pod (IPv4 and IPv6); empty before it has one
    # The UID of the pod in the container runtime (node.cri). For a static pod, the API shows a mirror pod with
    # a different UID: the runtime UID is in its annotation kubernetes.io/config.mirror. Else it is the uid.
    runtime_uid: str
    owner: str | None  # the controller owner (ownerReferences with controller=true) as "Kind/name", or None
    node_selector: dict[str, str]  # spec.nodeSelector; {} if none
    tolerations: list[Toleration]  # spec.tolerations; [] if none
    start_time: str  # status.startTime (RFC 3339): the kubelet took the pod; "" before
    qos_class: str  # status.qosClass: "Guaranteed", "Burstable" or "BestEffort"; "" if the API has none
    priority_class: str  # spec.priorityClassName; "" if none
    unschedulable: str | None  # the message of PodScheduled if its status is False; None if not
    containers: list[PodContainer]  # the init containers, then the containers, in the order of the spec
    raw: dict[str, Any] | None = field(default=None, compare=False, repr=False)  # the API object

    @classmethod
    def from_raw(cls, obj: dict[str, Any], raw: bool = False) -> "Pod":
        """The pod of an API object. A missing field gets its empty value. A missing phase is
        "Unknown".
        raw=True: .raw holds the API object. Else .raw is None.

        Returns:
            The Pod.

        Raises:
            JSONError: a field has a wrong type, for example a container status that is not an object or
                a restart count that is not a number. The message names the pod and the field."""
        obj, what = api_object(obj, "Pod")
        meta = field_dict(obj, what, "metadata")
        main = field_list(obj, what, "status", "containerStatuses")
        statuses = field_list(obj, what, "status", "initContainerStatuses") + main
        deleting = bool(meta.get("deletionTimestamp"))
        phase = str(field_dict(obj, what, "status").get("phase") or "Unknown")
        state = "Terminating" if deleting else phase
        if not deleting:
            for s in statuses:
                reason = str(field_dict(s, what, "state", "waiting").get("reason") or "")
                if reason:
                    state = reason
                    break
        spec, status = field_dict(obj, what, "spec"), field_dict(obj, what, "status")
        node = spec.get("nodeName")
        return cls(
            namespace=str(meta.get("namespace") or ""),
            name=str(meta.get("name") or ""),
            uid=str(meta.get("uid") or ""),
            node=str(node) if node else None,
            phase=phase,
            state=state,
            ready=bool(main) and all(s.get("ready") is True for s in main),
            restarts=sum(field_int(s.get("restartCount"), what, "restartCount") for s in statuses),
            deleting=deleting,
            ips=[str(p.get("ip")) for p in field_list(obj, what, "status", "podIPs") if p.get("ip")],
            runtime_uid=str(field_dict(obj, what, "metadata", "annotations").get(MIRROR) or meta.get("uid") or ""),
            owner=_owner(meta, what),
            node_selector={str(k): str(v) for k, v in field_dict(spec, what, "nodeSelector").items()},
            tolerations=[_toleration(t, what) for t in field_list(spec, what, "tolerations")],
            start_time=str(status.get("startTime") or ""),
            qos_class=str(status.get("qosClass") or ""),
            priority_class=str(spec.get("priorityClassName") or ""),
            unschedulable=_unschedulable(obj, what),
            containers=_containers(obj, what),
            raw=raw_data(raw, obj),
        )

    @property
    def label(self) -> str:
        """The name in the form namespace/name.

        Returns:
            "namespace/name".

        Raises:
            Nothing."""
        return f"{self.namespace}/{self.name}"

    @property
    def running(self) -> bool:
        """Tells if the pod runs.

        Returns:
            True if the phase is Running, each container is ready, and the pod has no deletionTimestamp.

        Raises:
            Nothing."""
        return self.phase == "Running" and self.ready and not self.deleting
