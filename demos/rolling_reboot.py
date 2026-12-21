"""Reboot the nodes of an inventory group one at a time, for example after a kernel update. Before
each reboot, the demo checks that the other nodes are Ready. ktest-api has no such guard: the
policy is in this demo, where you can read it.

Ctrl-C stops the demo at once (KeyboardInterrupt), as in any Python program. A reboot that was
running can be half done: run the demo again.

    python demos/rolling_reboot.py           # reboots the nodes at once, with no question
"""

import logging

import ktest_api

GROUP = "workers"  # the inventory group to reboot

log = logging.getLogger("rolling_reboot")


def not_ready(api: ktest_api.Platform, nodes: ktest_api.NodeGroup) -> list[str]:
    """The names of the nodes that are not Ready in the API."""
    names = []
    for n in nodes:
        status = api.k8s.node(n)
        if status is None or not status.ready:
            names.append(n.name)
    return names


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # httpx logs each request at INFO
    with ktest_api.Platform() as api:
        group = api.nodes.group(GROUP)
        if group is None:
            raise SystemExit(f"the inventory has no group {GROUP}")
        for node in group:
            others = api.nodes.others(node)
            assert others is not None  # the node is from the inventory
            down = not_ready(api, others)
            if down:
                raise SystemExit(f"not rebooting {node.name}: these nodes are not Ready: {', '.join(down)}")
            # One action: read the boot ID, start the reboot, and wait for a new boot ID. No prompt, no guard.
            # The default start: systemd-run --on-active=2 systemctl reboot, under sudo.
            boot = node.reboot(timeout="15m")
            api.wait.node_ready(node, boot_id=boot.new_boot_id, timeout="10m")
            api.wait.pods_settled(node, timeout="10m")
            log.info("%s: rebooted, down at %s, up at %s", node.name, boot.down_at, boot.up_at)


if __name__ == "__main__":
    main()
