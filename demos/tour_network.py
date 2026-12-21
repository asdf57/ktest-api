"""Tour: the network configuration of the node. It shows the interfaces, the routes, the policy rules,
the listening sockets, the iptables state of kube-proxy and Flannel, and tc. The demo changes nothing.

    python demos/tour_network.py
"""

import logging
import os

from collections import Counter

import ktest_api

NODE = os.environ.get("KTEST_NODE", "beelink")

log = logging.getLogger("tour_network")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # httpx logs each request at INFO
    with ktest_api.Platform() as api:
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

        # Routes and policy rules: typed results (ktest_api.Route, ktest_api.RouteRule).
        log.info("routes:")
        for route in node.netns.routes():
            via = f"via {route.gateway}" if route.gateway else ""
            log.info("  %-18s dev %-12s %s", route.destination, route.device, via)
        log.info("policy rules: %s", [(r.priority, r.table or r.action) for r in node.netns.route_rules()])

        # The listening sockets, with their processes (ss runs under sudo).
        for s in node.netns.sockets():
            log.info("  listen %s %s:%s %s", s.protocol, s.address, s.port, [p.name for p in s.processes])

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
        log.info("flannel subnet.env: %s", ", ".join(subnet.text.split()) if subnet else "missing")


if __name__ == "__main__":
    main()
