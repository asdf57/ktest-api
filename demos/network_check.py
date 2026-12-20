"""Checks the pod network on the node. A temporary pod on the node must reach each node and the API
server through eth0. It must carry full-size packets at the MTU of its interface without
fragmentation. The ping loss and the latency must stay low. Each result is a line with its
evidence. The demo deletes its namespace at the start and at the end. It only pings the other
nodes and watches them with tcpdump. It does not change them.

    python3 demos/network_check.py
"""

import sys

from lab import NODE, session


NAMESPACE = "ktest-api-demo-network"

with session() as api:
    api.k8s.delete("v1", "Namespace", NAMESPACE, wait="2m")  # the rest of an earlier run
    namespace = api.k8s.namespace(NAMESPACE)
    api.k8s.apply(
        {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": {"name": "probe", "namespace": NAMESPACE},
            "spec": {
                "nodeName": NODE,
                "terminationGracePeriodSeconds": 0,
                "containers": [{"name": "pause", "image": "registry.k8s.io/pause:3.10"}],
            },
        }
    )
    pod = api.wait.until(lambda: next(iter(api.k8s.running_pods(NAMESPACE)), None), timeout="3m", what="pod running")
    assert pod is not None  # until() returns the first true value

    eth0 = pod.netns.interface("eth0")
    if eth0 is None:
        sys.exit(f"{pod.label}: no eth0")
    print(f"{pod.label} on {NODE}: eth0 {', '.join(eth0.addresses)}, MTU {eth0.mtu}")

    api_server = api.k8s.get("v1", "Endpoints", "kubernetes", namespace="default") or {}
    subsets = api_server.get("subsets") or [{}]
    addresses = subsets[0].get("addresses") or [{}]
    api_ip = addresses[0].get("ip", "")

    for other in api.nodes:
        result = pod.netns.probe(other.netns).count(5).run()
        ok = all(
            [
                result.expect_reachable(),
                result.expect_loss(below=20),
                result.expect_path(out="eth0"),
                result.expect_latency(max_below_ms=20),
            ]
        )
        print(
            f"  -> node {other.name:<10} {result.received}/{result.sent} back,"
            f" avg {result.rtt_avg} ms {'ok' if ok else 'FAILED'}"
        )
    if api_ip:
        result = pod.netns.probe(api_ip).count(5).run()
        print(
            f"  -> API server {api_ip}: {result.received}/{result.sent} back"
            f" {'ok' if result.expect_reachable() else 'FAILED'}"
        )

    # Full-size packets across the overlay (to flannel.1 of a different node), with Don't Fragment set.
    # The MTU of the pod must fit, and one byte more must not fit. If not, the overlay fragments or
    # drops the packets.
    for remote in api.nodes.others(NODE):
        if remote.has_file("/sys/class/net/flannel.1"):
            fits = pod.netns.probe(remote.netns.at("flannel.1")).run().expect_mtu(eth0.mtu)
            print(f"  path MTU {eth0.mtu} over VXLAN to {remote.name}: {'ok' if fits else 'FAILED'}")

    namespace.undo()
