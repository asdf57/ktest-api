"""Show the facts of each node: the kernel, the uptime, the kubelet version, the conditions, the pods
that restart, and the errors of the kubelet in the last hour. The demo changes nothing.

    python demos/node_facts.py
"""

import logging
import os

from collections import Counter

import ktest_api

INVENTORY = os.environ.get("KTEST_INVENTORY", "/homelab/inventory/inventory.yaml")
SSH_KEY = os.environ.get("KTEST_SSH_KEY", "~/.ssh/id_ansible_mgmt") or None

log = logging.getLogger("node_facts")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    # Platform() reads the kubeconfig and the inventory. It records nothing and changes nothing. The
    # end of the with block stops the local SSH processes.
    with ktest_api.Platform(inventory=INVENTORY, ssh_key=SSH_KEY) as api:
        for node in api.nodes:
            # A command runs as the SSH user, exactly as written. These commands need no root.
            kernel, uptime = node.run("uname -r; cut -d' ' -f1 /proc/uptime").stdout.split()
            status = api.k8s.node(node)  # a typed K8sNode, or None if the node is not in the cluster
            kubelet = status.kubelet_version if status else "?"
            conditions = status.conditions if status else {}
            pods = api.k8s.pods(node=node)
            restarts = Counter({p.name: p.restarts for p in pods if p.restarts})
            # node.journal.entries() needs root for its own work, so it uses sudo. Its docstring tells this.
            errors = node.journal.entries(units=["kubelet"], priority="err", since="-1h")

            log.info("%s: kernel %s, up %.1f h, kubelet %s", node.name, kernel, float(uptime) / 3600, kubelet)
            log.info("  conditions: %s", conditions)
            log.info("  pods: %d, most restarts: %s", len(pods), restarts.most_common(3))
            log.info("  kubelet errors in the last hour: %d", len(errors.entries))


if __name__ == "__main__":
    main()
