"""Show the facts of each node: the OS, the kernel, the CPUs, the memory, the uptime, the clock, the
kubelet version, the conditions, the pods that restart, and the errors of the kubelet in the last hour.
The demo changes nothing.

    python demos/node_facts.py
"""

import logging
from collections import Counter

import ktest_api

log = logging.getLogger("node_facts")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # httpx logs each request at INFO
    # Platform() reads the kubeconfig and the inventory. It records nothing and changes nothing. The
    # end of the with block stops the local SSH processes.
    with ktest_api.Platform() as api:
        for node in api.nodes:
            # node.facts() runs five exact commands as the SSH user. They need no root.
            facts = node.facts()
            status = api.k8s.node(node)  # a typed K8sNode, or None if the node is not in the cluster
            kubelet = status.kubelet_version if status else "?"
            conditions = {k: c.status for k, c in status.conditions.items()} if status else {}
            # Each NodeCondition also has the reason and the time of its last change.
            ready = status.conditions.get("Ready") if status else None
            pods = api.k8s.pods(node=node)
            restarts = Counter({p.name: p.restarts for p in pods if p.restarts})
            # node.journal.entries() needs root for its own work, so it uses sudo. Its docstring tells this.
            errors = node.journal.entries(units=["kubelet"], priority="err", since="-1h")

            log.info(
                "%s: %s %s, kernel %s, %d CPUs (%s), %.1f GiB, up %.1f h, kubelet %s",
                node.name,
                facts.os_name,
                facts.os_version,
                facts.kernel,
                facts.cpus,
                facts.cpu_model,
                facts.memory_bytes / (1 << 30),
                facts.uptime / 3600,
                kubelet,
            )
            # clock_offset is None if systemd-timesyncd does not run on the node.
            log.info("  clock: NTP synchronized %s, offset %s s", facts.ntp_synchronized, facts.clock_offset)
            log.info("  conditions: %s", conditions)
            if ready is not None:
                log.info("  Ready: %s since %s (%s)", ready.status, ready.last_transition_time, ready.reason)
            log.info("  OS image of the kubelet: %s", status.os_image if status else "?")
            log.info("  pods: %d, most restarts: %s", len(pods), restarts.most_common(3))
            log.info("  kubelet errors in the last hour: %s", len(errors.entries) if errors else "(no boot)")


if __name__ == "__main__":
    main()
