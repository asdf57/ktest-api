"""Deploy two pods on different nodes, measure the latency between them, and delete them again. The
script cleans up itself, in its own code. ktest-api does not record or undo anything.

    python3 deploy_and_probe.py --inventory hosts.yaml --ssh-key ~/.ssh/id_ed25519 --nodes node1,node2
"""

import argparse

import ktest_api

parser = argparse.ArgumentParser()
parser.add_argument("--inventory", required=True)
parser.add_argument("--ssh-key", default="", help="the SSH key; empty: the SSH agent")
parser.add_argument("--nodes", default="", help="two nodes, for example node1,node2; empty: the first two nodes")
parser.add_argument("--namespace", default="latency-check")
args = parser.parse_args()
NS = args.namespace
LABELS = {"app": "latency-check"}  # the script's own labels: ktest-api adds none


def pod(name: str, node: str) -> ktest_api.JSON:
    labels: ktest_api.JSON = {**LABELS}
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": name,
            "namespace": NS,
            "labels": labels
        },
        "spec": {
            "nodeName": node,
            "containers": [{
                "name": "pause",
                "image": "registry.k8s.io/pause:3.10"
            }],
            "terminationGracePeriodSeconds": 0
        },
    }


with ktest_api.connect(inventory=args.inventory, ssh_key=args.ssh_key) as api:
    a, b = [api.node(n) for n in args.nodes.split(",")] if args.nodes else list(api.nodes)[:2]

    # Each change returns a Handle with the old state. The namespace handle knows if the namespace
    # existed before: undo() deletes it only if this call made it.
    namespace = api.k8s.namespace(NS)
    pods = api.k8s.apply([pod("probe-a", a.name), pod("probe-b", b.name)])
    try:
        api.wait.until(lambda: len(api.k8s.running_pods(NS, selector="app=latency-check")) == 2,
                       timeout="2m",
                       what="both pods run")
        src, dst = sorted(api.k8s.pods(NS, selector="app=latency-check"), key=lambda p: p.name)
        result = src.probe(dst).count(20).run()  # a measurement: it returns data, also for a failure
        print(f"{a.name} -> {b.name}: {result.received} of {result.sent} replies, rtt avg {result.rtt_avg} ms")
        verdict = result.expect_latency(max_below_ms=2.0)  # judges the data, records nothing
        print(f"{verdict.name}: {'ok' if verdict.ok else 'FAILED'}")
    finally:
        # The script decides to clean up, and when. If the process is killed, nothing cleans up:
        # run the script again, or delete the namespace by hand.
        pods.undo()
        namespace.undo()
