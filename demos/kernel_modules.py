"""Load a kernel module and unload it with the Handle. A second load of the same module changes nothing: its
Handle does nothing on undo(). It also shows that a module that the node does not have raises NotFound.

    python demos/kernel_modules.py

load_module() runs modprobe under sudo. The demo unloads the module in a `finally`. If the module was loaded
before the demo, the demo does not unload it.
"""

import logging
import os

import ktest_api

NODE = os.environ.get("KTEST_NODE", "beelink")
MODULE = "nlmon"  # the netlink monitor: a small module that makes no interface until a caller adds one

log = logging.getLogger("kernel_modules")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # httpx logs each request at INFO
    # Nodes() reads the inventory and the SSH key. It records nothing and changes nothing.
    with ktest_api.Nodes() as nodes:
        node = nodes.get(NODE)
        if node is None:
            raise SystemExit(f"no node {NODE} in the inventory")
        log.info("%s: %s is loaded: %s", node.name, MODULE, loaded(node))
        # load_module() reads /proc/modules, then runs modprobe. The Handle knows if the call loaded the module.
        first = node.load_module(MODULE)
        try:
            second = node.load_module(MODULE)  # the module is loaded: nothing changes
            second.undo()  # does nothing: the second call did not load the module
            log.info("%s: %s is loaded after the second undo(): %s", node.name, MODULE, loaded(node))
        finally:
            first.undo()  # nothing undoes the change unless the caller calls undo()
        log.info("%s: %s is loaded after undo(): %s", node.name, MODULE, loaded(node))

        try:
            node.load_module("nosuch_ktest_demo")
        except ktest_api.NotFound as e:
            log.info("a module that is not there: NotFound: %s", e)


def loaded(node: ktest_api.Node) -> bool:
    """Tell if the module of the demo is in /proc/modules."""
    return any(m.name == MODULE for m in node.kernel_modules())


if __name__ == "__main__":
    main()
