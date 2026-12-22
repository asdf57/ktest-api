"""Move a link into the network namespace of a process, give it an MTU and a new name, and undo each change
with its Handle. The demo makes a process in a new network namespace and a dummy link with netns.run() and
node.run(), and removes both at the end.

    python demos/netns_links.py

The actions run ip under sudo. The demo undoes each change in a `finally`, in the reverse order.
"""

import logging
import os

import ktest_api

NODE = os.environ.get("KTEST_NODE", "beelink")
DUMMY = "ktdemo1"  # a dummy link of the demo, in the host namespace
NEW_NAME = "eth1"  # its name in the namespace of the process
RENAMED = "ext1"
MTU = 1400
# A process in a new network namespace. unshare runs sleep in the same process: $! is the pid of the namespace.
START = "unshare --net sleep 600 </dev/null >/dev/null 2>&1 & echo $!"

log = logging.getLogger("netns_links")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    # Nodes() reads the inventory and the SSH key. It records nothing and changes nothing.
    with ktest_api.Nodes() as nodes:
        node = nodes.get(NODE)
        if node is None:
            raise SystemExit(f"no node {NODE} in the inventory")
        # The process and the dummy link are commands of the caller: ktest-api has no action for them.
        pid = int(node.run(["sh", "-c", START], sudo=True).stdout.strip())
        try:
            node.netns.run(["ip", "link", "add", DUMMY, "type", "dummy"], sudo=True)
            box = node.netns_of(pid)  # nothing runs: each call of box enters the namespace with nsenter
            show(box)
            handles = [node.netns.move_link(DUMMY, box, new_name=NEW_NAME)]  # the link is down: a new name is allowed
            try:
                handles.append(box.set_mtu(NEW_NAME, MTU))
                handles.append(box.rename_link(NEW_NAME, RENAMED))
                show(box)
                box.set_mtu(RENAMED, MTU).undo()  # the MTU is MTU already: nothing runs, and undo() does nothing
            finally:
                for handle in reversed(handles):
                    handle.undo()  # nothing undoes a change unless the caller calls undo()
            show(box)
            log.info("%s: %s is back: %s", node.name, DUMMY, node.netns.interface(DUMMY) is not None)
        finally:
            node.netns.delete_link(DUMMY, ignore_not_found=True)  # a cleanup: a link that is gone is not an error
            node.run(["kill", str(pid)], sudo=True)
        try:
            box.interfaces()
        except ktest_api.NotFound as e:
            log.info("a process that is gone: NotFound: %s", e)


def show(netns: ktest_api.NetNS) -> None:
    """Log the interfaces of the namespace."""
    log.info("%s: %s", netns.label, [(i.name, i.mtu, i.up) for i in netns.interfaces()])


if __name__ == "__main__":
    main()
