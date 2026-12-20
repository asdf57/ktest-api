"""Reboot the nodes of an inventory group one at a time, for example after a kernel update. Before
each reboot, the script checks that the other nodes are Ready. ktest-api has no such guard: the
policy is in this script, where you can read it.

Ctrl-C stops the script at once (KeyboardInterrupt), as in any Python program. A reboot that was
running can be half done: run the script again.

    python3 rolling_reboot.py --inventory hosts.yaml --ssh-key ~/.ssh/id_ed25519 --group workers
"""

import argparse
import logging
import sys

import ktest_api

parser = argparse.ArgumentParser()
parser.add_argument("--inventory", required=True)
parser.add_argument("--ssh-key", default="", help="the SSH key; empty: the SSH agent")
parser.add_argument("--group", default="workers")
args = parser.parse_args()


def not_ready(nodes: list[ktest_api.Node]) -> list[str]:
    names = []
    for n in nodes:
        conditions = (n.k8s_object() or {}).get("status", {}).get("conditions", [])
        ready = [c for c in conditions if c.get("type") == "Ready"]
        if not ready or ready[0].get("status") != "True":
            names.append(n.name)
    return names


logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
with ktest_api.Platform(inventory=args.inventory, ssh_key=args.ssh_key) as api:
    for node in api.nodes.group(args.group):
        down = not_ready(api.nodes.others(node))
        if down:
            sys.exit(f"not rebooting {node.name}: these nodes are not Ready: {', '.join(down)}")
        # One action: read the boot ID, start the reboot (default: systemctl reboot over SSH),
        # wait for a new boot ID. No prompt, no guard.
        boot = node.reboot(timeout="15m")
        api.wait.node_ready(node, boot_id=boot.new_boot_id, timeout="10m")
        api.wait.pods_settled(node, timeout="10m")
        print(f"{node.name}: rebooted, down at {boot.down_at}, up at {boot.up_at}")
