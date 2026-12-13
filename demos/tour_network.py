"""Tour: the network configuration of the node. It shows the interfaces, the routes, the iptables
state of kube-proxy and Flannel, and tc. The demo changes nothing.

    python3 demos/tour_network.py
"""

from collections import Counter

from lab import NODE, config

from ktest_api import connect

with connect(config()) as api:
    node = api.node(NODE)

    # Interfaces: a method with a typed result (ktest_api.net.Interface).
    interfaces = node.interfaces()
    veths = [i for i in interfaces if i.kind == "veth"]
    print(f"interfaces ({len(veths)} pod veths not listed):")
    for i in interfaces:
        if i.kind == "veth":
            continue
        vlan = f" vlan {i.vlan_id}" if i.vlan_id is not None else ""
        print(f"  {i.name:<16} {i.kind or '-':<8}{vlan} mtu {i.mtu:<5}"
              f" {'UP' if i.up else 'down':<4} {' '.join(i.addresses)}")

    # The JSON output of a tool: .json(), then the typed accessors.
    print("routes:")
    for route in node.run("ip -j route", check=False).json_list():
        via = route.str("gateway", default="")
        print(f"  {route.str('dst'):<18} dev {route.str('dev'):<12} {'via ' + via if via else ''}")

    # Text output: .lines().
    nat = node.run("iptables-save -t nat", sudo=True, check=False).lines()
    # ":KUBE-SVC-ABC123 - [0:0]" declares a chain. Count the chains by kind (KUBE-SVC, KUBE-SEP and others).
    chains = Counter("-".join(line[1:].split()[0].split("-")[:2]) for line in nat if line.startswith(":KUBE-"))
    print(f"iptables nat: {len(nat)} lines; kube-proxy chains: " + ", ".join(f"{k} {n}"
                                                                             for k, n in chains.most_common()))
    masquerade = [line for line in nat if "MASQUERADE" in line and "flannel" in line.lower()]
    print(f"  flannel masquerade rules: {len(masquerade)}")

    # tc: also a method (the qdiscs and the filters of each device).
    for dev in ("flannel.1", "cni0"):
        if node.has_file(f"/sys/class/net/{dev}"):
            tc = node.tc(dev)
            print(f"tc {dev}: qdiscs {[q.str('kind') for q in tc.qdiscs]}, "
                  f"{sum(len(f) for f in tc.filters.values())} filters")

    # Files: a method too. The lease of Flannel, as the node has it.
    subnet = node.file("/run/flannel/subnet.env")
    print("flannel subnet.env: " + (", ".join(subnet.split()) if subnet else "missing"))
