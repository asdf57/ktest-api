"""Check the pod network on the node. A temporary pod on the node must reach each node and the API
server through eth0. It must carry full-size packets at the MTU of its interface without
fragmentation. The ping loss and the latency must stay low. The demo logs each result.

The demo deletes its namespace at the start and at the end. It only pings the other nodes and
watches them with tcpdump. It does not change them.

    python demos/network_check.py
"""

import logging
import os

import ktest_api

INVENTORY = os.environ.get("KTEST_INVENTORY", "/homelab/inventory/inventory.yaml")
SSH_KEY = os.environ.get("KTEST_SSH_KEY", "~/.ssh/id_ansible_mgmt") or None
NODE = os.environ.get("KTEST_NODE", "beelink")
NAMESPACE = "ktest-api-demo-network"

log = logging.getLogger("network_check")


def verdict(ok: object) -> str:
    return "ok" if ok else "FAILED"


def check(api: ktest_api.Platform) -> None:
    """Make the pod and probe from it."""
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
    # until() returns the first true value: here the running pod.
    pod = api.wait.until(lambda: next(iter(api.k8s.running_pods(NAMESPACE)), None), timeout="3m", what="pod running")

    netns = api.pod_netns(pod)  # the network namespace of the pod, on its node
    eth0 = netns.interface("eth0")
    if eth0 is None:
        raise SystemExit(f"{pod.label}: no eth0")
    log.info("%s on %s: eth0 %s, MTU %d", pod.label, NODE, ", ".join(eth0.addresses), eth0.mtu)

    api_server = api.k8s.get("v1", "Endpoints", "kubernetes", namespace="default") or {}
    subset = next(iter(api_server.get("subsets") or []), {})
    address = next(iter(subset.get("addresses") or []), {})
    api_ip = address.get("ip", "")

    for other in api.nodes:
        result = netns.probe(other.netns).count(5).run()
        ok = all(
            [
                result.expect_reachable(),
                result.expect_loss(below=20),
                result.expect_path(out="eth0"),
                result.expect_latency(max_below_ms=20),
            ]
        )
        log.info(
            "  -> node %-10s %d/%d back, avg %s ms %s",
            other.name,
            result.received,
            result.sent,
            result.rtt_avg,
            verdict(ok),
        )
    if api_ip:
        result = netns.probe(api_ip).count(5).run()
        log.info(
            "  -> API server %s: %d/%d back %s",
            api_ip,
            result.received,
            result.sent,
            verdict(result.expect_reachable()),
        )

    # Full-size packets across the overlay (to flannel.1 of a different node), with Don't Fragment set.
    # The MTU of the pod must fit, and one byte more must not fit. If not, the overlay fragments or
    # drops the packets.
    for remote in api.nodes.others(NODE):
        if remote.has_file("/sys/class/net/flannel.1"):
            fits = netns.probe(remote.netns.at("flannel.1")).run().expect_mtu(eth0.mtu)
            log.info("  path MTU %d over VXLAN to %s: %s", eth0.mtu, remote.name, verdict(fits))


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    with ktest_api.Platform(inventory=INVENTORY, ssh_key=SSH_KEY) as api:
        api.k8s.delete("v1", "Namespace", NAMESPACE, wait="2m", ignore_not_found=True)  # the rest of an earlier run
        namespace = api.k8s.namespace(NAMESPACE)
        try:
            check(api)
        finally:
            namespace.undo()


if __name__ == "__main__":
    main()
