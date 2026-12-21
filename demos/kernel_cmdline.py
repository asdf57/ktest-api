"""The kernel command line and the cgroup version of each node. The demo changes nothing. It needs no
Kubernetes, so it uses ktest_api.Nodes with the inventory of $KTEST_INVENTORY.

    python demos/kernel_cmdline.py
"""

import logging

import ktest_api

log = logging.getLogger("kernel_cmdline")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    with ktest_api.Nodes() as nodes:
        for node in nodes:
            cmdline = node.kernel_cmdline(raw=True)
            log.info("%s: %s", node.name, cmdline.raw)
            for name, values in cmdline.params_all.items():
                log.info("  %s = %s", name, values[0] if len(values) == 1 else values)
            iommu = {k: v for k, v in cmdline.params.items() if "iommu" in k}
            log.info("  the iommu parameters: %s", iommu or "none")
            log.info("  the cgroup version: %d", node.cgroup_version())


if __name__ == "__main__":
    main()
