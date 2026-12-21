"""The network interfaces and devices of a node: ethtool data for each interface, and the SR-IOV,
devlink and Mellanox data of each device. The demo changes nothing.

    python demos/nic.py
"""

import logging
import os

import ktest_api

NODE = os.environ.get("KTEST_NODE", "beelink")

log = logging.getLogger("nic")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # httpx logs each request at INFO
    with ktest_api.Platform() as api:
        node = api.node(NODE)
        if node is None:
            raise SystemExit(f"no node {NODE} in the inventory")

        for eth in node.netns.interfaces():
            try:
                info, link = eth.driver(), eth.link()
            except ktest_api.CommandFailed as e:  # for example: ethtool is not installed
                log.warning("%s: %s", eth.name, e)
                continue
            on = sorted(name for name, f in (eth.features() or {}).items() if f.on)
            log.info(
                "%s: driver %s, speed %s Mb/s, link up %s, %d features on",
                eth.name,
                info.driver if info else "none",
                link.speed_mbps if link else "none",
                link.up if link else "none",
                len(on),
            )
            log.info("  rings %s, channels %s", eth.rings(), eth.channels())

        for dev in node.devices():
            log.info(
                "%s (%s): driver %s, role %s, interfaces %s",
                dev.address,
                dev.bus,
                dev.driver,
                dev.role,
                dev.interfaces(),
            )
            if dev.role == "pf":
                log.info("  VFs %d: %s", dev.vf_count(), [(vf.index, vf.mac, vf.vlan) for vf in dev.vfs() or []])
            if dev.role != "vf" and (mlx := dev.mlx()):
                log.info("  firmware %s", mlx.firmware().version)
                pending = {k: p for k, p in mlx.config().items() if p.current != p.next_boot}
                log.info("  firmware settings that wait for a reboot: %s", pending or "none")

        if node.dpkg.packages("mlnx-ofed-kernel*"):
            log.info("OFED: %s", node.mlnx_ofed_version())


if __name__ == "__main__":
    main()
