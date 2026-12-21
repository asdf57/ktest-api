"""Change one sysctl of a node and set it back with the Handle. It also shows that a sysctl that the
kernel does not have raises NotFound, and that a value that the kernel refuses raises CommandFailed.

    python demos/set_sysctl.py

set_sysctl() writes under sudo. The demo sets the old value back in a `finally`.
"""

import logging
import os

import ktest_api

NODE = os.environ.get("KTEST_NODE", "beelink")
NAME = "net.ipv4.tcp_keepalive_time"  # each Linux kernel has it; a change of it does not stop a connection
VALUE = "600"

log = logging.getLogger("set_sysctl")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # httpx logs each request at INFO
    # Platform() reads the kubeconfig and the inventory. It records nothing and changes nothing.
    with ktest_api.Platform() as api:
        node = api.node(NODE)
        if node is None:
            raise SystemExit(f"no node {NODE} in the inventory")
        log.info("%s: %s is %s", node.name, NAME, node.sysctl([NAME])[NAME])
        # set_sysctl() reads the old value, then writes the new value. The Handle keeps the old value.
        handle = node.set_sysctl(NAME, VALUE)
        try:
            log.info("%s: %s is %s after the change", node.name, NAME, node.sysctl([NAME])[NAME])
        finally:
            handle.undo()  # nothing undoes the change unless the caller calls undo()
        log.info("%s: %s is %s after undo()", node.name, NAME, node.sysctl([NAME])[NAME])

        try:
            node.set_sysctl("net.nosuch_ktest_demo", "1")
        except ktest_api.NotFound as e:
            log.info("a sysctl that is not there: NotFound: %s", e)
        try:
            node.set_sysctl(NAME, "not-a-number")  # the kernel refuses it: nothing changes
        except ktest_api.CommandFailed as e:
            log.info("a value that the kernel refuses: CommandFailed: %s", e)


if __name__ == "__main__":
    main()
