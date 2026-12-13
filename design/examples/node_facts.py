"""SKETCH of the target design (not runnable today). See design/examples/README.md.

Print the facts of each node: the kernel, the uptime, the kubelet version, the conditions, the
pods that restart, and the errors of the kubelet in the last hour. It changes nothing.

    python3 node_facts.py --inventory hosts.yaml --ssh-key ~/.ssh/id_ed25519
"""

import argparse
from collections import Counter

import ktest_api

parser = argparse.ArgumentParser()
parser.add_argument("--inventory", required=True)
parser.add_argument("--ssh-key", default="")
args = parser.parse_args()

# connect() opens SSH master connections and reads the inventory. It records nothing and changes
# nothing. close() at the end of the block stops the local ssh processes.
with ktest_api.connect(inventory=args.inventory, ssh_key=args.ssh_key) as api:
    for node in api.nodes:
        # A command runs as the SSH user, exactly as written. These commands need no root.
        kernel, uptime = node.run("uname -r; cut -d' ' -f1 /proc/uptime").stdout.split()
        obj = node.k8s_object() or ktest_api.Json()
        kubelet = obj.str("status", "nodeInfo", "kubeletVersion", default="?")
        conditions = {c.str("type"): c.str("status") for c in obj.objs("status", "conditions", default=[])}
        pods = node.pods()
        restarts = Counter({p.name: p.restarts for p in pods if p.restarts})
        # node.journal() needs root for its own work, so it uses sudo itself. Its docstring tells this.
        errors = node.journal(units=["kubelet"], priority="err", since="-1h")

        print(f"{node.name}: kernel {kernel}, up {float(uptime) / 3600:.1f}h, kubelet {kubelet}")
        print(f"  conditions: {conditions}")
        print(f"  pods: {len(pods)}, most restarts: {restarts.most_common(3)}")
        print(f"  kubelet errors in the last hour: {len(errors.entries)}")
