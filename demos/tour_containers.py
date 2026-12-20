"""Tour: the containers of the node as the runtime sees them (node.cri).

The demo compares them with the pods that the Kubernetes API schedules on the node. It shows the
containers that restart. It shows the pods where the two sources do not agree. The demo changes
nothing.

    python demos/tour_containers.py
"""

import logging
import os

from collections import Counter

import ktest_api

INVENTORY = os.environ.get("KTEST_INVENTORY", "/homelab/inventory/inventory.yaml")
SSH_KEY = os.environ.get("KTEST_SSH_KEY", "~/.ssh/id_ansible_mgmt") or None
NODE = os.environ.get("KTEST_NODE", "beelink")

log = logging.getLogger("tour_containers")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    with ktest_api.Platform(inventory=INVENTORY, ssh_key=SSH_KEY) as api:
        node = api.node(NODE)
        if node is None:
            raise SystemExit(f"no node {NODE} in the inventory")

        # Get the data of the container runtime, through crictl. The methods return Sandbox and Container objects.
        version = node.cri.version()
        log.info(
            "crictl %s, %s %s, CRI %s",
            version.crictl,
            version.runtime_name,
            version.runtime_version,
            version.cri_api_version,
        )
        sandboxes = node.cri.sandboxes()
        containers = node.cri.containers()
        log.info(
            "runtime: %d sandboxes (%s), %d containers (%s)",
            len(sandboxes),
            dict(Counter(s.state for s in sandboxes)),
            len(containers),
            dict(Counter(c.state for c in containers)),
        )

        # Show the containers with the most restarts. The runtime counts the restarts in `attempt`.
        for c in sorted(containers, key=lambda c: -c.attempt)[:5]:
            log.info("  attempt %4d  %-8s %s/%s [%s]", c.attempt, c.state, c.pod_namespace, c.pod_name, c.name)

        # Show why the last run of the most restarted container ended. Show its last log lines.
        if containers:
            worst = max(containers, key=lambda c: c.attempt)
            status = node.cri.status(worst)
            if status is not None:
                log.info(
                    "%s [%s]: %s, exit %s, %r",
                    worst.pod_name,
                    worst.name,
                    status.state,
                    status.exit_code,
                    status.reason,
                )
            log.info("  last log lines: %s", (node.cri.logs(worst, tail=3) or "").strip().splitlines())

        # Get the pods of the same node from the API.
        pods = api.k8s.pods(node=node)
        log.info("API: %d pods scheduled here (%s)", len(pods), dict(Counter(p.state for p in pods)))

        # Find the pods where the two sources do not agree. Compare the runtime UIDs.
        # The runtime UID is also correct for static pods.
        ready = {s.pod_uid for s in sandboxes if s.state == "ready"}
        no_sandbox = [p.label for p in pods if p.running and p.runtime_uid not in ready]
        orphans = ready - {p.runtime_uid for p in pods}
        log.info("ready sandboxes that the API does not know: %d", len(orphans))
        if no_sandbox:
            log.error("FAIL: running pods without a ready sandbox [%s]: %s", node.name, no_sandbox)
        else:
            log.info("ok: each running pod has a ready sandbox [%s]", node.name)

        # Show the sandbox and the containers of one pod.
        if pods:
            pod = pods[0]
            box = node.cri.sandbox(pod)
            if box is not None:
                log.info(
                    "%s: sandbox %s (%s), created %s s after the boot", pod.label, box.id[:13], box.state, box.created
                )
            else:
                log.info("%s: no sandbox", pod.label)
            for c in node.cri.containers(pod=pod):
                log.info("  [%s] %s, attempt %d, image %s", c.name, c.state, c.attempt, c.image)


if __name__ == "__main__":
    main()
