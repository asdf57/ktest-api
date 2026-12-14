"""Reboot the node one time, and show what the session does.

node.reboot() has three steps:
1. It reads the boot ID.
2. The start function starts the reboot. This demo uses the method of the lab (see lab.py).
3. It waits until the node answers with a new boot ID.
If the boot ID does not change, node.reboot() raises an exception.

ktest-api does not check the other nodes, and it does not ask a question. After the reboot,
wait.node_ready() waits until the API reports the node Ready with the new boot ID.

    python3 demos/reboot.py           # reboots the node at once, with no question
"""

from lab import NODE, config, reboot_start

from ktest_api import connect

with connect(config()) as api:
    node = api.node(NODE)
    print(f"{node.name}: boot ID before the reboot: {node.boot_id()}")

    boot = node.reboot(via=reboot_start(node), timeout="20m")
    print(f"{node.name}: boot ID after the reboot:  {boot.new_boot_id}")
    print(f"  reboot started: {boot.issued_at}")
    print(f"  node went down: {boot.down_at or 'not seen'}")  # None if the session did not see it
    print(f"  node came back: {boot.up_at}")

    ready = api.wait.node_ready(node, boot_id=boot.new_boot_id, timeout="10m")
    print(f"  node Ready in the API {ready.elapsed:.0f}s after it came back")
