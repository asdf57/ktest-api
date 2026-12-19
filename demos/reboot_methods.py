"""How node.reboot(via=...) starts a reboot.

via is a function with no arguments. It starts the reboot and returns, or it raises an exception if
the reboot did not start. node.reboot() reads the boot ID before it, and waits for a new boot ID
after it. Without via, the node reboots with systemctl reboot over SSH. For example:
    node.reboot(via=lambda: osb.cold_boot(node))
    node.reboot(via=lambda: subprocess.run(["./bmc-cycle.sh", node.address], check=True))

This demo does not reboot the node. It shows what occurs when the start fails: node.reboot() raises
the error of the start, and the node stays in its boot.

    python3 demos/reboot_methods.py
"""

import subprocess

from lab import NODE, session

with session() as api:
    target = api.node(NODE)
    before = target.boot_id()

    def dry_run() -> None:
        """A start that writes what a real start does, and then fails, so that the node does not reboot."""
        print(f"would power-cycle {target.name} at {target.address}")
        raise RuntimeError("dry run: the reboot did not start")

    for start in (dry_run, lambda: subprocess.run(["sh", "-c", "exit 3"], check=True)):
        try:
            target.reboot(via=start)
        except (RuntimeError, subprocess.CalledProcessError) as e:
            print(f"{start.__name__}: {type(e).__name__}: {e}")

    print(f"{target.name}: the boot ID did not change: {target.boot_id() == before}")
