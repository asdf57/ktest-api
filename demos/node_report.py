"""A short report of a node, from SSH and the Kubernetes API together: the OS, the kernel, kubelet
and containerd, the data of the API (conditions, capacity), the state of its pods, the pressure
stall information and the failed units. The demo changes nothing.

    python demos/node_report.py
"""

import logging
import os

from collections import Counter

import ktest_api

INVENTORY = os.environ.get("KTEST_INVENTORY", "/homelab/inventory/inventory.yaml")
SSH_KEY = os.environ.get("KTEST_SSH_KEY", "~/.ssh/id_ansible_mgmt") or None
NODE = os.environ.get("KTEST_NODE", "beelink")

log = logging.getLogger("node_report")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    with ktest_api.Platform(inventory=INVENTORY, ssh_key=SSH_KEY) as api:
        node = api.node(NODE)
        if node is None:
            raise SystemExit(f"no node {NODE} in the inventory")

        # One SSH round trip for the data of the node.
        host = node.run(
            ". /etc/os-release; echo \"$PRETTY_NAME\"; uname -r; cut -d' ' -f1 /proc/uptime; nproc; "
            "awk '/MemTotal/ {print int($2/1024)}' /proc/meminfo; "
            "containerd --version | awk '{print $3}'; stat -fc %T /sys/fs/cgroup",
            check=True,
        ).stdout.splitlines()
        os_name, kernel, uptime, cpus, mem_mb, containerd, cgroupfs = host
        cgroup = "v2" if cgroupfs == "cgroup2fs" else "v1"

        # The data of the API for the same node: a typed K8sNode.
        status = api.k8s.node(node)
        kubelet = status.kubelet_version if status else "?"
        conditions = status.conditions if status else {}
        allocatable = status.allocatable if status else {}

        pods = api.k8s.pods(node=node)
        states = Counter(p.state for p in pods)
        restarting = sorted((p for p in pods if p.restarts), key=lambda p: -p.restarts)[:5]

        # /proc/pressure: the part of the last 10 s in which some task waited for the resource.
        pressure = {}
        for resource in ("cpu", "memory", "io"):
            line = node.file(f"/proc/pressure/{resource}") or ""
            pressure[resource] = line.split("avg10=")[1].split()[0] if "avg10=" in line else "n/a"

        timeline = node.systemd.boot_timeline(units=["containerd.service", "kubelet.service"])

        log.info("%s (%s)", node.name, node.address)
        log.info("  %s, kernel %s, cgroup %s, up %.1f h", os_name, kernel, cgroup, float(uptime) / 3600)
        log.info(
            "  %s CPUs, %.1f GiB; allocatable %s CPU, %s pods",
            cpus,
            int(mem_mb) / 1024,
            allocatable.get("cpu", "?"),
            allocatable.get("pods", "?"),
        )
        log.info("  kubelet %s, containerd %s", kubelet, containerd)
        log.info("  conditions: %s", ", ".join(f"{k}={v}" for k, v in sorted(conditions.items())))
        for name, unit in timeline.units.items():
            if unit is None:
                log.info("  %s: no such unit", name)
                continue
            log.info(
                "  %s: %s/%s, %d restarts, active at %ss since boot",
                name,
                unit.active_state,
                unit.sub_state,
                unit.restarts,
                unit.active,
            )
        log.info("  failed units: %s", ", ".join(timeline.failed) or "none")
        log.info("  pressure (avg10 %%): %s", ", ".join(f"{k} {v}" for k, v in pressure.items()))
        log.info("  %d pods: %s", len(pods), ", ".join(f"{n} {s}" for s, n in states.most_common()))
        for p in restarting:
            log.info("    %4d restarts  %s/%s", p.restarts, p.namespace, p.name)

        if status is not None and status.ready:
            log.info("ok: node %s is Ready", node.name)
        else:
            log.error("FAIL: node %s is not Ready: %s", node.name, conditions)
        if timeline.failed:
            log.warning("warn: %s has failed units: %s", node.name, timeline.failed)
        else:
            log.info("ok: %s has no failed units", node.name)


if __name__ == "__main__":
    main()
