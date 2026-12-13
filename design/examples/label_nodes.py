"""SKETCH of the target design (not runnable today). See design/examples/README.md.

Set a label on each node from its inventory groups: role=<group> for the groups that you give. The
change stays: this is the purpose of the script. ktest-api does not undo it when the script ends.

    python3 label_nodes.py --inventory hosts.yaml --groups workers,infra
"""

import argparse

import ktest_api

parser = argparse.ArgumentParser()
parser.add_argument("--inventory", required=True)
parser.add_argument("--groups", required=True)
parser.add_argument("--dry-run", action="store_true")
args = parser.parse_args()
wanted = args.groups.split(",")

with ktest_api.connect(inventory=args.inventory) as api:
    for node in api.nodes:
        role = next((g for g in wanted if g in node.groups), None)
        current = (node.k8s_object() or ktest_api.Json()).str("metadata", "labels", "role", default=None)
        if role is None or role == current:
            continue
        print(f"{node.name}: role {current} -> {role}")
        if not args.dry_run:
            # The handle can restore the old value. The script does not call undo(): it wants the
            # change to stay. Nothing calls undo() later.
            api.k8s.label("v1", "Node", node.name, {"role": role})
