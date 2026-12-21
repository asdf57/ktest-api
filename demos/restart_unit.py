"""Restart the kubelet of a node, then wait until it is Ready again. The wait is a step of the demo:
node.systemd.restart() only runs `systemctl restart`. It also shows that a unit that is not there raises
NotFound.

    python demos/restart_unit.py

The restart stops the kubelet for some seconds. The pods of the node continue to run.
"""

import logging
import os

import ktest_api

NODE = os.environ.get("KTEST_NODE", "beelink")
UNIT = "kubelet"

log = logging.getLogger("restart_unit")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # httpx logs each request at INFO
    # Platform() reads the kubeconfig and the inventory. It records nothing and changes nothing.
    with ktest_api.Platform() as api:
        node = api.node(NODE)
        if node is None:
            raise SystemExit(f"no node {NODE} in the inventory")
        before = node.systemd.unit(UNIT)
        log.info("%s: %s main pid %s", node.name, UNIT, before.main_pid if before else "-")
        # restart() runs `systemctl restart -- kubelet` under sudo. systemctl waits for the stop and the
        # start of the unit. restart() does not wait for more.
        node.systemd.restart(UNIT)
        after = node.systemd.unit(UNIT)
        log.info("%s: %s main pid %s, %s", node.name, UNIT, after.main_pid if after else "-",
                 after.active_state if after else "-")  # fmt: skip
        # The caller decides what to wait for: here, the node is Ready in the API again.
        api.wait.node_ready(node, timeout="5m")
        log.info("%s is Ready", node.name)

        try:
            node.systemd.restart("nosuch-ktest-demo")
        except ktest_api.NotFound as e:
            log.info("a unit that is not there: NotFound: %s", e)


if __name__ == "__main__":
    main()
