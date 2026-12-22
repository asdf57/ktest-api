"""Show the CNI configuration files of each node: the file that the container runtime uses (the first by
name), its network name and its plugins. It changes nothing.

    python demos/cni_configs.py

node.cni_configs() runs under sudo by default: containerd and kind make /etc/cni/net.d with the mode 0700.
"""

import logging

import ktest_api

log = logging.getLogger("cni_configs")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # httpx logs each request at INFO
    # Platform() reads the kubeconfig and the inventory. It records nothing and changes nothing.
    with ktest_api.Platform() as api:
        for node in api.nodes:
            configs = node.cni_configs()
            if configs is None:
                log.info("%s: no /etc/cni/net.d", node.name)
                continue
            if not configs:
                log.info("%s: /etc/cni/net.d has no CNI configuration file", node.name)
                continue
            used = configs[0]  # the container runtime uses the first file by name
            log.info(
                "%s: %s: network %s, CNI %s, plugins %s",
                node.name,
                used.path,
                used.name,
                used.cni_version,
                used.plugins,
            )
            for other in configs[1:]:
                log.info("%s: not used: %s (%s)", node.name, other.path, other.name)


if __name__ == "__main__":
    main()
