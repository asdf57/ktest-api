"""How node.reboot(via=...) starts a reboot.

via is a function with no arguments. It starts the reboot and returns, or it raises an exception if
the reboot did not start. node.reboot() reads the boot ID before it, and waits for a new boot ID
after it. Without via, the node reboots with systemctl reboot over SSH. For example:
    node.reboot(via=lambda: osb.cold_boot(node))
    node.reboot(via=lambda: shell(f"./bmc-cycle.sh {node.address}"))

This demo does not reboot the node. It shows what occurs when the start fails: node.reboot() raises
the error of the start, and the node stays in its boot.

    python3 demos/reboot_methods.py
"""

from lab import NODE, config

from ktest_api import KtestError, connect, shell

with connect(config()) as api:
    target = api.node(NODE)
    before = target.boot_id()

    def dry_run() -> None:
        """A start that writes what a real start does, and then fails, so that the node does not reboot."""
        shell(f"echo would power-cycle {target.name} at {target.address}")
        raise RuntimeError("dry run: the reboot did not start")

    for start in (dry_run, lambda: shell("exit 3")):
        try:
            target.reboot(via=start)
        except (RuntimeError, KtestError) as e:
            print(f"{start.__name__}: {type(e).__name__}: {e}")

    print(f"{target.name}: the boot ID did not change: {target.boot_id() == before}")
