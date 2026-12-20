"""Deploy two pods on different nodes, measure the latency between them, and delete them again. The
demo cleans up in its own code. ktest-api does not record or undo anything.

    python demos/deploy_and_probe.py

The demo uses the first two nodes of the inventory.
"""

import logging
import os

from typing import Any

import ktest_api

INVENTORY = os.environ.get("KTEST_INVENTORY", "/homelab/inventory/inventory.yaml")
SSH_KEY = os.environ.get("KTEST_SSH_KEY", "~/.ssh/id_ansible_mgmt") or None
NAMESPACE = "ktest-api-demo-probe"
LABELS = {"app": "latency-check"}  # the labels of the demo: ktest-api adds none

log = logging.getLogger("deploy_and_probe")


def pod(name: str, node: str) -> dict[str, Any]:
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": name, "namespace": NAMESPACE, "labels": dict(LABELS)},
        "spec": {
            "nodeName": node,
            "containers": [{"name": "pause", "image": "registry.k8s.io/pause:3.10"}],
            "terminationGracePeriodSeconds": 0,
        },
    }


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    with ktest_api.Platform(inventory=INVENTORY, ssh_key=SSH_KEY) as api:
        a, b = list(api.nodes)[:2]

        # Each change returns a Handle with the old state. The namespace handle knows if the namespace
        # existed before: undo() deletes it only if this call made it.
        namespace = api.k8s.namespace(NAMESPACE)
        pods = api.k8s.apply([pod("probe-a", a.name), pod("probe-b", b.name)])
        try:
            api.wait.until(
                lambda: len(api.k8s.running_pods(NAMESPACE, selector="app=latency-check")) == 2,
                timeout="2m",
                what="both pods run",
            )
            src, dst = sorted(api.k8s.pods(NAMESPACE, selector="app=latency-check"), key=lambda p: p.name)
            result = (
                api.pod_netns(src).probe(api.pod_netns(dst)).count(20).run()
            )  # a measurement: it returns data, also for a failure
            log.info(
                "%s -> %s: %d of %d replies, rtt avg %s ms",
                a.name,
                b.name,
                result.received,
                result.sent,
                result.rtt_avg,
            )
            verdict = result.expect_latency(max_below_ms=5.0)  # judges the data, records nothing
            if verdict.ok:
                log.info("ok: %s", verdict.name)
            else:
                log.error("FAIL: %s: %s", verdict.name, verdict.evidence)
        finally:
            # The demo decides to clean up, and when. If the process is killed, nothing cleans up:
            # run the demo again, or delete the namespace by hand.
            pods.undo()
            namespace.undo()


if __name__ == "__main__":
    main()
