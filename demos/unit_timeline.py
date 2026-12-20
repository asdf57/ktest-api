"""Show every unit that started in the current boot of the node, in the order of its start, as
`systemd-analyze plot` does. For each unit: the start of its activation, the time it became active,
and the time between the two. The demo changes nothing.

    python demos/unit_timeline.py
"""

import logging
import os

import ktest_api

INVENTORY = os.environ.get("KTEST_INVENTORY", "/homelab/inventory/inventory.yaml")
SSH_KEY = os.environ.get("KTEST_SSH_KEY", "~/.ssh/id_ansible_mgmt") or None
NODE = os.environ.get("KTEST_NODE", "beelink")

log = logging.getLogger("unit_timeline")


def seconds(value: float | None, width: int) -> str:
    """A time in seconds, or "-" if there is no time."""
    return f"{value:{width}.2f}" if value is not None else f"{'-':>{width}}"


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    with ktest_api.Platform(inventory=INVENTORY, ssh_key=SSH_KEY) as api:
        node = api.node(NODE)
        if node is None:
            raise SystemExit(f"no node {NODE} in the inventory")
        units = node.systemd.unit_timeline()
        log.info("%s: %d units started in this boot (seconds since the boot)", node.name, len(units))
        log.info("  %8s %8s %7s  unit", "start", "active", "took")
        for u in units:
            took = u.active - u.activating if u.active is not None and u.activating is not None else None
            log.info(
                "  %s %s %s  %s (%s)",
                seconds(u.activating, 8),
                seconds(u.active, 8),
                seconds(took, 7),
                u.name,
                u.active_state,
            )


if __name__ == "__main__":
    main()
