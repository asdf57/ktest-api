"""The network interfaces and devices of a node: ethtool data for each interface, and the SR-IOV,
devlink and Mellanox data of each device. The demo changes nothing.

    python demos/nic.py
"""

import logging
import os

import ktest_api

INVENTORY = os.environ.get("KTEST_INVENTORY", "/homelab/inventory/inventory.yaml")
SSH_KEY = os.environ.get("KTEST_SSH_KEY", "~/.ssh/id_ansible_mgmt") or None
NODE = os.environ.get("KTEST_NODE", "beelink")

log = logging.getLogger("nic")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    with ktest_api.Platform(inventory=INVENTORY, ssh_key=SSH_KEY) as api:
        node = api.node(NODE)
        if node is None:
            raise SystemExit(f"no node {NODE} in the inventory")

        for eth in node.netns.interfaces():
            try:
                info, link = eth.driver(), eth.link()
            except ktest_api.CommandFailed as e:  # for example: ethtool is not installed
                log.warning("%s: %s", eth.name, e)
                continue
            on = sorted(name for name, f in eth.features().items() if f.on)
            log.info(
                "%s: driver %s, speed %s Mb/s, link up %s, %d features on",
                eth.name,
                info.driver,
                link.speed_mbps,
                link.up,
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
                log.info("  VFs %d: %s", dev.vf_count(), [(vf.index, vf.mac, vf.vlan) for vf in dev.vfs()])
            if dev.role != "vf" and (mlx := dev.mlx()):
                log.info("  firmware %s", mlx.firmware().version)
                pending = {k: p for k, p in mlx.config().items() if p.current != p.next_boot}
                log.info("  mlxconfig changes that wait for a reboot: %s", pending or "none")

        log.info("OFED: %s", node.ofed_version() or "not installed")


if __name__ == "__main__":
    main()
