"""Show the resource use of each node: the CPU and the memory against the allocatable values of the node,
and the pods that use the most CPU. The kubelet measures the values. The demo changes nothing.

    python demos/node_usage.py
"""

import logging

import ktest_api


log = logging.getLogger("node_usage")

TOP_PODS = 3  # the busiest pods to show for each node


def cpu_cores(quantity: str) -> float:
    """The CPU of a Kubernetes quantity in cores: "4" or "3800m"."""
    return int(quantity[:-1]) / 1000 if quantity.endswith("m") else float(quantity)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # httpx logs each request at INFO
    # Platform() reads the kubeconfig and the inventory. It records nothing and changes nothing.
    with ktest_api.Platform() as api:
        for status in api.k8s.nodes():
            # k8s.usage() sends one fixed GET: the stats summary of the kubelet, through the API server.
            usage = api.k8s.usage(status.name)
            if usage is None:
                log.info("%s: not in the API now", status.name)
                continue
            allocatable = cpu_cores(status.allocatable.get("cpu", "0"))
            cpu = usage.cpu_cores or 0.0
            log.info(
                "%s: CPU %.2f of %.1f cores, memory %.1f GiB, root filesystem %.0f%% used, %d pods",
                usage.node,
                cpu,
                allocatable,
                (usage.memory_bytes or 0) / (1 << 30),
                100 * (usage.fs_used_bytes or 0) / (usage.fs_capacity_bytes or 1),
                len(usage.pods),
            )
            # A value is None when the kubelet has no value yet, for example for a new pod.
            busiest = sorted(usage.pods, key=lambda p: p.cpu_cores or 0.0, reverse=True)[:TOP_PODS]
            for pod in busiest:
                log.info(
                    "  %s/%s: CPU %.3f cores, memory %.0f MiB",
                    pod.namespace,
                    pod.name,
                    pod.cpu_cores or 0.0,
                    (pod.memory_bytes or 0) / (1 << 20),
                )


if __name__ == "__main__":
    main()
