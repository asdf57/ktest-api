"""How node.reboot(via=...) starts a reboot.

via is a function with no arguments. It starts the reboot and returns, or it raises an exception if
the reboot did not start. node.reboot() reads the boot ID before it, and waits for a new boot ID
after it. Without via, the node reboots with systemctl reboot over SSH. For example:
    node.reboot(via=lambda: osb.cold_boot(node))
    node.reboot(via=lambda: subprocess.run(["./bmc-cycle.sh", node.address], check=True))

This demo does not reboot the node. It shows what occurs when the start fails: node.reboot() raises
the error of the start, and the node stays in its boot.

    python demos/reboot_methods.py
"""

import logging
import os
import subprocess

import ktest_api

INVENTORY = os.environ.get("KTEST_INVENTORY", "/homelab/inventory/inventory.yaml")
SSH_KEY = os.environ.get("KTEST_SSH_KEY", "~/.ssh/id_ansible_mgmt") or None
NODE = os.environ.get("KTEST_NODE", "beelink")

log = logging.getLogger("reboot_methods")


def dry_run(node: ktest_api.Node) -> None:
    """A start that logs what a real start does, and then fails, so that the node does not reboot.

    Raises RuntimeError always."""
    log.info("would power-cycle %s at %s", node.name, node.address)
    raise RuntimeError("dry run: the reboot did not start")


def failing_command() -> None:
    """A start command that fails with exit code 3.

    Raises subprocess.CalledProcessError always."""
    subprocess.run(["sh", "-c", "exit 3"], check=True)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    with ktest_api.Platform(inventory=INVENTORY, ssh_key=SSH_KEY) as api:
        node = api.node(NODE)
        if node is None:
            raise SystemExit(f"no node {NODE} in the inventory")
        before = node.boot_id()

        for name, start in (("dry_run", lambda: dry_run(node)), ("failing_command", failing_command)):
            try:
                node.reboot(via=start)
            except (RuntimeError, subprocess.CalledProcessError) as e:
                log.info("%s: %s: %s", name, type(e).__name__, e)

        log.info("%s: the boot ID did not change: %s", node.name, node.boot_id() == before)


if __name__ == "__main__":
    main()
