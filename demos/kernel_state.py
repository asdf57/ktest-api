"""Show the state of the kernel of each node: the connection tracking table and its drop counters, the
modules of the container network, and some sysctls. The demo changes nothing.

    python demos/kernel_state.py
"""

import logging

import ktest_api


log = logging.getLogger("kernel_state")

# The modules that a container network often needs.
MODULES = ("br_netfilter", "overlay", "vxlan", "nf_conntrack")
# The sysctls to show. The last one is not in each kernel: sysctl() gives None for it.
SYSCTLS = ["net.ipv4.ip_forward", "net.bridge.bridge-nf-call-iptables", "net.netfilter.nf_conntrack_max", "net.nosuch"]


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    # Platform() reads the kubeconfig and the inventory. It records nothing and changes nothing.
    with ktest_api.Platform() as api:
        for node in api.nodes:
            # Each question reads files of /proc as the SSH user, with one exact command.
            table = node.conntrack()  # None: the module nf_conntrack is not loaded
            if table is None:
                log.info("%s: no connection tracking", node.name)
            else:
                log.info(
                    "%s: conntrack %d of %d entries (%.0f%%), drop %s, early_drop %s, insert_failed %s",
                    node.name,
                    table.count,
                    table.max,
                    100 * table.count / table.max,
                    table.drop,
                    table.early_drop,
                    table.insert_failed,
                )
            loaded = {m.name: m for m in node.kernel_modules()}
            for name in MODULES:
                module = loaded.get(name)
                used_by = ", ".join(module.used_by) if module else ""
                log.info("  module %s: %s %s", name, module.state if module else "not loaded", used_by)
            for name, value in node.sysctl(SYSCTLS).items():
                log.info("  %s = %s", name, value)


if __name__ == "__main__":
    main()
