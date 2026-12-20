"""The settings that each demo uses. The defaults are the reboot lab, as its runner container sees
it. The kubeconfig comes from $KUBECONFIG.

To use the demos with a different cluster, set these environment variables:
    KTEST_INVENTORY=<file>       the Ansible inventory (default: the lab's inventory)
    KTEST_SSH_KEY=<file>         the SSH key (default: the lab's key). Empty: the SSH agent.
    KTEST_NODE=<node name>       the node that the demos use (default: beelink)
    KTEST_REBOOT_COMMAND=<cmd>   a reboot command on this machine (default: the operator script
                                 of the lab if it exists, if not systemctl reboot over SSH)

Run a demo from the root of the ktest-api checkout: python demos/<name>.py.
"""

import json
import logging
import os
import subprocess
import sys

from collections.abc import Callable
from typing import Any

from ktest_api import Node, Platform
from ktest_api._json import plain

NODE = os.environ.get("KTEST_NODE", "beelink")

# In the lab, the platform operator controls the power of the nodes. This script asks the operator
# for the reboot.
OPERATOR_SCRIPT = "/work/ktest-site/reboot-via-operator.sh"


def session(user: str | None = None) -> Platform:
    """Open the session of the demos. The log goes to stderr. The report of the demo goes to stdout."""
    logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    return Platform(
        inventory=os.environ.get("KTEST_INVENTORY", "/homelab/inventory/inventory.yaml"),
        ssh_key=os.environ.get("KTEST_SSH_KEY", "~/.ssh/id_ansible_mgmt") or None,
        user=user,
    )


def reboot_start(node: Node) -> Callable[[], object] | None:
    """The start of a reboot for node.reboot(via=...): KTEST_REBOOT_COMMAND, the lab's operator
    script, or None (systemctl reboot over SSH, the default). The command gets KTEST_NODE and
    KTEST_BOOT_ID."""
    command = os.environ.get("KTEST_REBOOT_COMMAND") or (OPERATOR_SCRIPT if os.path.exists(OPERATOR_SCRIPT) else "")
    if not command:
        return None
    return lambda: run_reboot_command(command, node)


def run_reboot_command(command: str, node: Node) -> None:
    """Run the reboot command on this machine, with KTEST_NODE and KTEST_BOOT_ID.

    Raises subprocess.CalledProcessError if the command fails."""
    env = {**os.environ, "KTEST_NODE": node.name, "KTEST_BOOT_ID": node.boot_id()}
    subprocess.run(["sh", "-c", command], env=env, timeout=30 * 60, check=True)


def report(name: str, ok: object, node: Node | str | None = None, evidence: Any = None, severity: str = "fail") -> bool:
    """Print a result line: "ok", "FAIL" or "warn", the name and the node. A result that is not ok
    also prints the evidence. The arguments match those of t.check in a ktest scenario."""
    word = "ok  " if ok else ("warn" if severity == "warn" else "FAIL")
    where = f" [{node.name if isinstance(node, Node) else node}]" if node else ""
    print(f"{word} {name}{where}")
    if not ok and evidence is not None:
        print("     " + json.dumps(plain(evidence)))
    return bool(ok)
