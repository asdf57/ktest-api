"""Add 100 ms of latency to the network of one pod, and remove it again. The demo makes two
temporary pods on the node and pings between them. It adds a netem delay in the namespace of one
pod. It pings again, deletes the delay, and pings again. The demo deletes its namespace at the
start (the rest of an earlier run) and at the end, in a finally block.

    python demos/pod_latency.py
"""

import logging
import os

from typing import Any

import ktest_api

INVENTORY = os.environ.get("KTEST_INVENTORY", "/homelab/inventory/inventory.yaml")
SSH_KEY = os.environ.get("KTEST_SSH_KEY", "~/.ssh/id_ansible_mgmt") or None
NODE = os.environ.get("KTEST_NODE", "beelink")
DELAY_MS = 100
NAMESPACE = "ktest-api-demo-latency"

log = logging.getLogger("pod_latency")


def pause_pod(name: str) -> dict[str, Any]:
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": name, "namespace": NAMESPACE},
        "spec": {
            "nodeName": NODE,
            "containers": [{"name": "pause", "image": "registry.k8s.io/pause:3.10"}],
            "terminationGracePeriodSeconds": 0,
        },
    }


def ping(api: ktest_api.Platform, source: ktest_api.Pod, destination: ktest_api.Pod) -> float:
    """The average RTT of 10 pings, in ms."""
    result = api.pod_netns(source).probe(api.pod_netns(destination)).count(10).run()
    return result.rtt_avg or 0.0


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    with ktest_api.Platform(inventory=INVENTORY, ssh_key=SSH_KEY) as api:
        api.k8s.delete("v1", "Namespace", NAMESPACE, wait="2m", ignore_not_found=True)  # the rest of an earlier run
        namespace = api.k8s.namespace(NAMESPACE)
        try:
            api.k8s.apply([pause_pod("a"), pause_pod("b")])
            # status= and report_every= show the state of the pods each 5 seconds while the wait continues.
            api.wait.until(
                lambda: len(api.k8s.running_pods(NAMESPACE)) == 2,
                timeout="3m",
                what="both pods running",
                status=lambda: ", ".join(f"{p.name} {p.state}" for p in api.k8s.pods(NAMESPACE)) or "no pod",
                report_every="5s",
            )
            a, b = sorted(api.k8s.pods(NAMESPACE), key=lambda p: p.name)

            before = ping(api, a, b)
            api.pod_netns(a).run(["tc", "qdisc", "add", "dev", "eth0", "root", "netem", "delay", f"{DELAY_MS}ms"])
            during = ping(api, a, b)
            # The qdisc is in the pod: the namespace delete also removes it.
            api.pod_netns(a).run(["tc", "qdisc", "del", "dev", "eth0", "root"])
            after = ping(api, a, b)
        finally:
            namespace.undo()

        log.info("%s -> %s on %s, average RTT over 10 pings:", a.label, b.label, NODE)
        log.info("  before        %8.3f ms", before)
        log.info("  netem %d ms  %8.3f ms", DELAY_MS, during)
        log.info("  removed       %8.3f ms", after)

        if during - before >= DELAY_MS * 0.9:
            log.info("ok: netem adds about %d ms", DELAY_MS)
        else:
            log.error("FAIL: netem does not add %d ms: before %.3f, during %.3f", DELAY_MS, before, during)
        if after < before + 5:
            log.info("ok: the RTT is normal again")
        else:
            log.error("FAIL: the RTT is not normal again: before %.3f, after %.3f", before, after)


if __name__ == "__main__":
    main()
