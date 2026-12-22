"""Change the network of a node and undo each change with its Handle: a VLAN interface, its state, an
address and a route. The parent is a dummy interface that the demo makes and removes with netns.run(). An
action on an object in the asked state changes nothing. Another VLAN with the same name raises CommandFailed.

    python demos/netns_changes.py

The actions run ip under sudo. The demo undoes each change in a `finally`, in the reverse order.
"""

import logging
import os

import ktest_api

NODE = os.environ.get("KTEST_NODE", "beelink")
DUMMY = "ktdemo0"  # the parent: a dummy interface of the demo
VLAN_ID = 100
VLAN = f"{DUMMY}.{VLAN_ID}"
ADDRESS = "198.18.100.1/24"  # 198.18.0.0/15: the benchmark network of RFC 2544, not routed
ROUTE = "198.19.100.0/24"

log = logging.getLogger("netns_changes")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # httpx logs each request at INFO
    # Platform() reads the kubeconfig and the inventory. It records nothing and changes nothing.
    with ktest_api.Platform() as api:
        node = api.node(NODE)
        if node is None:
            raise SystemExit(f"no node {NODE} in the inventory")
        netns = node.netns
        # The dummy parent is a command of the caller: ktest-api has no action for it.
        netns.run(["ip", "link", "add", DUMMY, "type", "dummy"], sudo=True)
        try:
            show(netns)
            handles = [netns.add_vlan(DUMMY, VLAN_ID, VLAN)]  # the new interface is down
            try:
                handles.append(netns.set_link(VLAN, up=True))
                handles.append(netns.add_address(VLAN, ADDRESS))
                handles.append(netns.add_route(ROUTE, dev=VLAN))
                show(netns)
                netns.add_vlan(DUMMY, VLAN_ID, VLAN).undo()  # the same VLAN interface: nothing changes
                netns.add_address(VLAN, ADDRESS).undo()  # the same address: nothing changes
                try:
                    netns.add_vlan(DUMMY, VLAN_ID + 1, VLAN)
                except ktest_api.CommandFailed as e:
                    log.info("a name that exists with another VLAN: CommandFailed: %s", e.result.stderr.strip())
            finally:
                for handle in reversed(handles):
                    handle.undo()  # nothing undoes a change unless the caller calls undo()
            show(netns)
        finally:
            netns.run(["ip", "link", "delete", DUMMY], sudo=True)


def show(netns: ktest_api.NetNS) -> None:
    """Log the interfaces of the demo and their routes."""
    for interface in netns.interfaces():
        if interface.name.startswith(DUMMY):
            log.info(
                "%s: %s up=%s vlan=%s %s",
                netns.label,
                interface.name,
                interface.up,
                interface.vlan_id,
                interface.addresses,
            )
    routes = [r.destination for r in netns.routes() if r.device.startswith(DUMMY)]
    log.info("%s: the routes of the demo: %s", netns.label, routes)


if __name__ == "__main__":
    main()
