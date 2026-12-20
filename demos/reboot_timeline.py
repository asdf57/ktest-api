"""Reboot the node and measure the time of its recovery, from start to end.

If the boot ID does not change, node.reboot() raises an exception. The demo logs the time of each
milestone. The milestones are: SSH is back, containerd and kubelet are active, the node is Ready,
and each pod is settled. The node samplers (pressure during the boot) are a part of ktest. See
scenarios/examples/observe_reboot.py of ktest.

    python demos/reboot_timeline.py           # reboots the node at once, with no question

KTEST_REBOOT_COMMAND sets a reboot command on this machine. The command gets KTEST_NODE and
KTEST_BOOT_ID in its environment.
"""

import logging
import os
import subprocess
import time

from collections.abc import Callable

import ktest_api

INVENTORY = os.environ.get("KTEST_INVENTORY", "/homelab/inventory/inventory.yaml")
SSH_KEY = os.environ.get("KTEST_SSH_KEY", "~/.ssh/id_ansible_mgmt") or None
NODE = os.environ.get("KTEST_NODE", "beelink")
REBOOT_COMMAND = os.environ.get("KTEST_REBOOT_COMMAND", "")
# In the lab, the platform operator controls the power of the nodes. This script asks the operator
# for the reboot.
OPERATOR_SCRIPT = "/work/ktest-site/reboot-via-operator.sh"

log = logging.getLogger("reboot_timeline")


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
        api.wait.pods_settled(node, timeout="10m")

        started = time.monotonic()
        boot = node.reboot(via=reboot_start(node))  # returns when SSH answers with a new boot ID
        ssh_back = time.monotonic() - started
        api.wait.node_ready(node, boot_id=boot.new_boot_id, timeout="10m")
        ready = time.monotonic() - started
        settled = api.wait.pods_settled(node, timeout="15m", check=False)
        settled_after = time.monotonic() - started

        tl = node.systemd.boot_timeline(units=["containerd.service", "kubelet.service"])

        log.info("%s: boot %s -> %s", node.name, (boot.old_boot_id or "")[:8], (boot.new_boot_id or "")[:8])
        log.info("  since the start of the reboot:")
        log.info("    SSH back with the new boot   %6.0fs", ssh_back)
        log.info("    node Ready in the API        %6.0fs", ready)
        log.info("    every pod settled            %6.0fs%s", settled_after, "" if settled else "  (NOT settled)")
        log.info("  in the new boot (seconds since the boot):")
        log.info("    userspace                    %6.1fs", tl.userspace or 0)
        for name, unit in tl.units.items():
            log.info("    %-28s %6.1fs", name, (unit.active if unit else None) or 0)


if __name__ == "__main__":
    main()
