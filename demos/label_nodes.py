"""Set a label on each node from its inventory groups: role=<group> for the groups in GROUPS. The
change stays: this is the purpose of the demo. ktest-api does not undo it when the demo ends.

    python demos/label_nodes.py

DRY_RUN is True: the demo only logs the changes. Set DRY_RUN to False to set the labels.
"""

import logging

import ktest_api

GROUPS = ["workers", "infra"]  # the first group of a node that is in this list gives its role
DRY_RUN: bool = True

log = logging.getLogger("label_nodes")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # httpx logs each request at INFO
    with ktest_api.Platform() as api:
        for node in api.nodes:
            role = next((g for g in GROUPS if g in node.inventory.groups), None)
            status = api.k8s.node(node, raw=True)
            current = (status.raw or {}).get("metadata", {}).get("labels", {}).get("role") if status else None
            if role is None or role == current:
                log.info("%s: role %s, no change", node.name, current)
                continue
            log.info("%s: role %s -> %s%s", node.name, current, role, " (dry run)" if DRY_RUN else "")
            if not DRY_RUN:
                # The handle can restore the old value. The demo does not call undo(): it wants the
                # change to stay. Nothing calls undo() later.
                api.k8s.set_labels("v1", "Node", node.name, {"role": role})


if __name__ == "__main__":
    main()
