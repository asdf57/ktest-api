"""Show the state of some systemd units on each node: active or not, the result, the restarts, the main
process and the exit of the last main process. The demo changes nothing.

    python demos/unit_state.py
"""

import logging

import ktest_api


log = logging.getLogger("unit_state")

UNITS = ("kubelet", "containerd", "nosuch-ktest-demo")  # the last one is not on the nodes: unit() gives None


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    # Platform() reads the kubeconfig and the inventory. It records nothing and changes nothing.
    with ktest_api.Platform() as api:
        for node in api.nodes:
            for name in UNITS:
                # systemd.unit() runs one exact command as the SSH user: systemctl show with a fixed list of
                # properties. Environment is never among them.
                unit = node.systemd.unit(name)
                if unit is None:
                    log.info("%s: %s: no such unit", node.name, name)
                    continue
                log.info(
                    "%s: %s: %s/%s, result %s, %d restarts, main pid %s, last exit code %d (status %d), file %s",
                    node.name,
                    unit.name,
                    unit.active_state,
                    unit.sub_state,
                    unit.result,
                    unit.restarts,
                    unit.main_pid,
                    unit.exec_main_code,
                    unit.exec_main_status,
                    unit.fragment_path,
                )


if __name__ == "__main__":
    main()
