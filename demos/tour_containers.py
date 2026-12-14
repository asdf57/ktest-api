"""Tour: the containers of the node as the runtime sees them (node.cri), next to the pods that the
Kubernetes API schedules there. It shows the sandboxes that are not ready, the containers that
restart, and the pods where the two sources do not agree. The demo changes nothing.

    python3 demos/tour_containers.py
"""

from collections import Counter

from lab import NODE, config, report

from ktest_api import connect

with connect(config()) as api:
    node = api.node(NODE)

    # The data of the container runtime, through crictl: typed Sandbox and Container objects.
    version = node.cri.version()
    print(f"crictl {version.crictl}, {version.runtime_name} {version.runtime_version}, CRI {version.cri_api_version}")
    sandboxes = node.cri.sandboxes()
    containers = node.cri.containers()
    print(
        f"runtime: {len(sandboxes)} sandboxes ({dict(Counter(s.state for s in sandboxes))}), "
        f"{len(containers)} containers ({dict(Counter(c.state for c in containers))})"
    )

    # The containers with the most restarts: the attempt counter of the runtime.
    for c in sorted(containers, key=lambda c: -c.attempt)[:5]:
        print(f"  attempt {c.attempt:>4}  {c.state:<8} {c.pod_namespace}/{c.pod_name} [{c.name}]")

    # The data of the API for the same node: typed Pods.
    pods = node.pods()
    print(f"API: {len(pods)} pods scheduled here ({dict(Counter(p.state for p in pods))})")

    # The pods where the two sources do not agree, by pod UID.
    ready = {s.pod_uid for s in sandboxes if s.state == "ready"}
    no_sandbox = [p for p in pods if p.running and p.uid not in ready]
    orphans = ready - {p.uid for p in pods}
    print(f"running in the API without a ready sandbox: {[p.label for p in no_sandbox] or 'none'}")
    print(f"ready sandboxes the API does not know: {len(orphans)}")
    report("every running pod has a ready sandbox", not no_sandbox, node=node, evidence=[p.label for p in no_sandbox])

    # One pod: its sandbox and its containers.
    if pods:
        pod = pods[0]
        box = node.cri.sandbox(pod)
        print(
            f"{pod.label}: sandbox {box.id[:13] if box else None} ({box.state if box else '-'}), "
            f"created {box.created if box else '-'} s after the boot"
        )
        for c in node.cri.containers(pod=pod):
            print(f"  [{c.name}] {c.state}, attempt {c.attempt}, image {c.image}")
