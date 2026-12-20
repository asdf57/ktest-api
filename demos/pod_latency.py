"""Add 100 ms of latency to the network of one pod, and remove it again. The demo makes two
temporary pods on the node and pings between them. It adds a netem delay in the namespace of one
pod. It pings again, deletes the delay, and pings again. The demo deletes its namespace at the
start (the rest of an earlier run) and at the end, in a finally block.

    python3 demos/pod_latency.py
"""

from typing import Any
from lab import NODE, session, report

from ktest_api import Pod

DELAY_MS = 100
NAMESPACE = "ktest-api-demo-latency"


def pause_pod(ns: str, pod: str, node: str) -> dict[str, Any]:
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": pod, "namespace": ns},
        "spec": {
            "nodeName": node,
            "containers": [{"name": "pause", "image": "registry.k8s.io/pause:3.10"}],
            "terminationGracePeriodSeconds": 0,
        },
    }


def ping(source: Pod, destination: Pod) -> float:
    result = source.netns.probe(destination.netns).count(10).run()
    result.expect_reachable()
    return result.rtt_avg or 0.0


with session() as api:
    api.k8s.delete("v1", "Namespace", NAMESPACE, wait="2m")  # the rest of an earlier run
    namespace = api.k8s.namespace(NAMESPACE)
    try:
        for name in ("a", "b"):
            api.k8s.apply(pause_pod(NAMESPACE, name, NODE))
        # status= and report_every= show the state of the pods each 5 seconds while the wait continues.
        api.wait.until(
            lambda: len(api.k8s.running_pods(NAMESPACE)) == 2,
            timeout="3m",
            what="both pods running",
            status=lambda: ", ".join(f"{p.name} {p.state}" for p in api.k8s.pods(NAMESPACE)) or "no pod",
            report_every="5s",
        )
        a, b = sorted(api.k8s.pods(NAMESPACE), key=lambda p: p.name)

        before = ping(a, b)
        a.netns.run(["tc", "qdisc", "add", "dev", "eth0", "root", "netem", "delay", f"{DELAY_MS}ms"])
        during = ping(a, b)
        a.netns.run(
            ["tc", "qdisc", "del", "dev", "eth0", "root"]
        )  # the qdisc is in the pod: the namespace delete also removes it
        after = ping(a, b)
    finally:
        namespace.undo()

    print(f"{a.label} -> {b.label} on {NODE}, average RTT over 10 pings:")
    print(f"  before        {before:8.3f} ms")
    print(f"  netem {DELAY_MS} ms  {during:8.3f} ms")
    print(f"  removed       {after:8.3f} ms")

    report(
        f"netem adds about {DELAY_MS} ms",
        during - before >= DELAY_MS * 0.9,
        evidence={"before": before, "during": during},
    )
    report("the RTT is normal again", after < before + 5, evidence={"before": before, "after": after})
