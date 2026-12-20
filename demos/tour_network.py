"""Tour: the network configuration of the node. It shows the interfaces, the routes, the iptables
state of kube-proxy and Flannel, and tc. The demo changes nothing.

    python demos/tour_network.py
"""

import logging
import os

from collections import Counter

import ktest_api

INVENTORY = os.environ.get("KTEST_INVENTORY", "/homelab/inventory/inventory.yaml")
SSH_KEY = os.environ.get("KTEST_SSH_KEY", "~/.ssh/id_ansible_mgmt") or None
NODE = os.environ.get("KTEST_NODE", "beelink")

log = logging.getLogger("tour_network")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    with ktest_api.Platform(inventory=INVENTORY, ssh_key=SSH_KEY) as api:
        node = api.node(NODE)
        if node is None:
            raise SystemExit(f"no node {NODE} in the inventory")

        # Interfaces: a method with a typed result (ktest_api.Interface).
        interfaces = node.netns.interfaces()
        veths = [i for i in interfaces if i.kind == "veth"]
        log.info("interfaces (%d pod veths not listed):", len(veths))
        for i in interfaces:
            if i.kind == "veth":
                continue
            vlan = f" vlan {i.vlan_id}" if i.vlan_id is not None else ""
            log.info(
                "  %-16s %-8s%s mtu %-5d %-4s %s",
                i.name,
                i.kind or "-",
                vlan,
                i.mtu,
                "UP" if i.up else "down",
                " ".join(i.addresses),
            )

        # The JSON output of a tool: .json_list() gives plain dicts. Read them with .get().
        log.info("routes:")
        for route in node.run("ip -j route", check=False).json_list():
            via = route.get("gateway", "")
            log.info("  %-18s dev %-12s %s", route.get("dst", ""), route.get("dev", ""), "via " + via if via else "")

        # Text output: .lines().
        nat = node.run("iptables-save -t nat", sudo=True, check=False).lines()
        # ":KUBE-SVC-ABC123 - [0:0]" declares a chain. Count the chains by kind (KUBE-SVC, KUBE-SEP and others).
        chains = Counter("-".join(line[1:].split()[0].split("-")[:2]) for line in nat if line.startswith(":KUBE-"))
        log.info(
            "iptables nat: %d lines; kube-proxy chains: %s",
            len(nat),
            ", ".join(f"{k} {n}" for k, n in chains.most_common()),
        )
        masquerade = [line for line in nat if "MASQUERADE" in line and "flannel" in line.lower()]
        log.info("  flannel masquerade rules: %d", len(masquerade))

        # tc: also a method (the qdiscs and the filters of each device).
        for dev in ("flannel.1", "cni0"):
            tc = node.netns.tc(dev)  # None if the device does not exist
            if tc is not None:
                kinds = [q.kind for q in tc.qdiscs]
                log.info("tc %s: qdiscs %s, %d filters", dev, kinds, sum(len(f) for f in tc.filters.values()))

        # Files: a method too. The lease of Flannel, as the node has it.
        subnet = node.file("/run/flannel/subnet.env")
        log.info("flannel subnet.env: %s", ", ".join(subnet.split()) if subnet else "missing")


if __name__ == "__main__":
    main()
