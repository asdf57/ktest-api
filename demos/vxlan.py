"""Show the VXLAN interfaces of each node: the VNI, the port, the local address and the underlay
interface. Then show the FDB and the neighbor entries of each VXLAN interface: for Flannel, one entry
for each remote node. The demo changes nothing.

    python demos/vxlan.py
"""

import logging

import ktest_api


log = logging.getLogger("vxlan")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # httpx logs each request at INFO
    with ktest_api.Platform() as api:
        for node in api.nodes:
            # .vxlan is None for an interface that is not a vxlan interface.
            for i in node.netns.interfaces():
                vx = i.vxlan
                if vx is None:
                    continue
                log.info(
                    "%s %s: vni %s, port %s, local %s, device %s, mtu %d, mac %s",
                    node.name,
                    i.name,
                    vx.id,
                    vx.port,
                    vx.local,
                    vx.device,
                    i.mtu,
                    i.mac,
                )
                # fdb() runs bridge under sudo. It returns None if the interface is gone now.
                for entry in node.netns.fdb(i.name) or []:
                    log.info("  fdb %s -> %s (%s)", entry.mac, entry.destination or "-", entry.state)
                for n in node.netns.neighbors():
                    if n.device == i.name:
                        log.info("  neighbor %s -> %s %s", n.address, n.mac, n.states)


if __name__ == "__main__":
    main()
