"""Reboot the node one time, and show what ktest-api does.

node.reboot() has three steps:
1. It reads the boot ID.
2. The start function starts the reboot. See reboot_start() below.
3. It waits until the node answers with a new boot ID.
If the boot ID does not change, node.reboot() raises an exception.

ktest-api does not check the other nodes, and it does not ask a question. After the reboot,
wait.node_ready() waits until the API reports the node Ready with the new boot ID.

    python demos/reboot.py           # reboots the node at once, with no question

KTEST_REBOOT_COMMAND sets a reboot command on this machine. The command gets KTEST_NODE and
KTEST_BOOT_ID in its environment.
"""

import logging
import os
import subprocess

from collections.abc import Callable

import ktest_api

INVENTORY = os.environ.get("KTEST_INVENTORY", "/homelab/inventory/inventory.yaml")
SSH_KEY = os.environ.get("KTEST_SSH_KEY", "~/.ssh/id_ansible_mgmt") or None
NODE = os.environ.get("KTEST_NODE", "beelink")
REBOOT_COMMAND = os.environ.get("KTEST_REBOOT_COMMAND", "")
# In the lab, the platform operator controls the power of the nodes. This script asks the operator
# for the reboot.
OPERATOR_SCRIPT = "/work/ktest-site/reboot-via-operator.sh"

log = logging.getLogger("reboot")


def run_reboot_command(command: str, node: ktest_api.Node) -> None:
    """Run the reboot command on this machine, with KTEST_NODE and KTEST_BOOT_ID.

    Raises subprocess.CalledProcessError if the command fails."""
    env = {**os.environ, "KTEST_NODE": node.name, "KTEST_BOOT_ID": node.boot_id()}
    subprocess.run(["sh", "-c", command], env=env, timeout=30 * 60, check=True)


def reboot_start(node: ktest_api.Node) -> Callable[[], object] | None:
    """The start of the reboot: KTEST_REBOOT_COMMAND, the operator script of the lab, or None.
    None: node.reboot() uses systemctl reboot over SSH."""
    command = REBOOT_COMMAND or (OPERATOR_SCRIPT if os.path.exists(OPERATOR_SCRIPT) else "")
    if not command:
        return None
    return lambda: run_reboot_command(command, node)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    with ktest_api.Platform(inventory=INVENTORY, ssh_key=SSH_KEY) as api:
        node = api.node(NODE)
        if node is None:
            raise SystemExit(f"no node {NODE} in the inventory")
        log.info("%s: boot ID before the reboot: %s", node.name, node.boot_id())

        boot = node.reboot(via=reboot_start(node), timeout="20m")
        log.info("%s: boot ID after the reboot:  %s", node.name, boot.new_boot_id)
        log.info("  reboot started: %s", boot.issued_at)
        log.info("  node went down: %s", boot.down_at or "not seen")  # None if ktest-api did not see it
        log.info("  node came back: %s", boot.up_at)

        ready = api.wait.node_ready(node, boot_id=boot.new_boot_id, timeout="10m")
        log.info("  node Ready in the API %.0fs after it came back", ready.elapsed)


if __name__ == "__main__":
    main()
