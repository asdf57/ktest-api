"""The Mellanox devices of each node: the PCI data, SR-IOV, devlink, the firmware and the firmware settings. The
demo changes nothing. It needs no Kubernetes, so it uses ktest_api.Nodes with the inventory of
$KTEST_INVENTORY. The node needs the mstflint package. mstconfig takes about 4 seconds for each card. The
demo reads the firmware and the configuration one time for each card: the ports of one card have the same
serial number.

    python demos/mellanox.py
"""

import logging

import ktest_api
from ktest_api import Device, Node

SETTINGS = ["SRIOV_EN", "NUM_OF_VFS"]

log = logging.getLogger("mellanox")


def show_device(node: Node, dev: Device) -> tuple[str, int]:
    """Log the data of one device. Returns the serial number of its card ("" if devlink shows none) and
    the count of its VFs. A VF whose interface is in another network namespace (a pod) is not in
    node.devices(): the PF lists it."""
    pf = dev.pf()
    role = f"VF of {pf.address}" if pf else dev.role.upper()
    log.info("%s %s: %s, driver %s, NUMA node %s", node.name, dev.address, role, dev.driver, dev.numa_node)
    for name in dev.interfaces():
        eth = node.netns.interface(name)
        info = eth.driver() if eth else None
        log.info("  interface %s: driver version %s, firmware %s", name, info and info.version, info and info.firmware)
    count = dev.vf_count()
    if count is not None:
        log.info("  VFs: %d enabled of %d", count.enabled, count.total)
    vfs = dev.vfs() or []  # None if the device is not a PF
    for vf in vfs:
        log.info(
            "  VF %d: %s, MAC %s, VLAN %d, spoof check %s, trust %s, link state %s",
            vf.index,
            vf.address,
            vf.mac,
            vf.vlan,
            vf.spoof_check,
            vf.trust,
            vf.link_state,
        )
    info = dev.devlink_info()
    if info is None:
        log.info("  devlink: no instance")
        return "", len(vfs)
    log.info("  devlink: driver %s, serial %s", info.driver, info.serial_number)
    log.info("  versions: fixed %s, running %s, stored %s", info.fixed, info.running, info.stored)
    params = {p.name: p.values for p in dev.devlink_params()}
    log.info("  devlink params: %s", params or "none")
    return info.serial_number, len(vfs)


def show_card(dev: Device) -> None:
    """Log the firmware and the firmware settings (mstconfig) of the card of a device."""
    mlx = dev.mlx()
    if mlx is None:
        return
    fw = mlx.firmware()
    log.info("  firmware %s, PSID %s, release date %s", fw.version, fw.psid, fw.release_date)
    for name, p in mlx.config(SETTINGS).items():  # a quick read of a few settings
        log.info("  %s: current %s, next boot %s", name, p.current, p.next_boot)
    for name, p in mlx.config().items():
        pending = "" if p.current == p.next_boot else f" (next boot: {p.next_boot})"
        log.info("  setting %s = %s, default %s%s", name, p.current, p.default, pending)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    with ktest_api.Nodes() as nodes:
        for node in nodes:
            cards: set[str] = set()
            pfs = vfs = 0
            for dev in node.devices():
                if not dev.driver.startswith("mlx"):
                    continue
                serial, count = show_device(node, dev)
                pfs += dev.role == "pf"
                vfs += count
                if dev.role != "vf" and serial not in cards:
                    cards.add(serial)
                    show_card(dev)
            log.info("%s: %d Mellanox cards, %d PFs, %d VFs", node.name, len(cards), pfs, vfs)


if __name__ == "__main__":
    main()
