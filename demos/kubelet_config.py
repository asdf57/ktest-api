"""Show the kubelet configuration of each node, and the fields that are not the same on all nodes. A
difference can explain why a pod runs on one node and not on another. The demo changes nothing.

    python demos/kubelet_config.py
"""

import dataclasses
import logging

import ktest_api

log = logging.getLogger("kubelet_config")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # httpx logs each request at INFO
    # Platform() reads the kubeconfig and the inventory. It records nothing and changes nothing.
    with ktest_api.Platform() as api:
        configs = []
        for status in api.k8s.nodes():
            # kubelet_config() sends one fixed GET: the configz of the kubelet, through the API server.
            config = api.k8s.kubelet_config(status.name)
            if config is None:
                log.info("%s: not in the API now", status.name)
                continue
            log.info(
                "%s: cgroup driver %s, max pods %s, eviction %s, logs %s x %s, DNS %s",
                config.node,
                config.cgroup_driver,
                config.max_pods,
                config.eviction_hard,
                config.container_log_max_files,
                config.container_log_max_size,
                config.cluster_dns,
            )
            configs.append(dataclasses.asdict(config))
        # The fields with more than one value: node is different on each node.
        for name in configs[0] if configs else []:
            values = {str(c[name]) for c in configs}
            if name != "node" and len(values) > 1:
                log.info("not the same on all nodes: %s: %s", name, sorted(values))


if __name__ == "__main__":
    main()
