"""Tour: the containers of the node as the runtime sees them (node.cri).

The demo compares them with the pods that the Kubernetes API schedules on the node. It shows the
containers that restart. It shows the pods where the two sources do not agree. The demo changes
nothing.

    python3 demos/tour_containers.py
"""

from collections import Counter

from lab import NODE, config, report

from ktest_api import connect

with connect(config()) as api:
    node = api.node(NODE)

    # Get the data of the container runtime, through crictl. The methods return Sandbox and Container objects.
    version = node.cri.version()
    print(f"crictl {version.crictl}, {version.runtime_name} {version.runtime_version}, CRI {version.cri_api_version}")
    sandboxes = node.cri.sandboxes()
    containers = node.cri.containers()
    print(
        f"runtime: {len(sandboxes)} sandboxes ({dict(Counter(s.state for s in sandboxes))}), "
        f"{len(containers)} containers ({dict(Counter(c.state for c in containers))})"
    )

    # Show the containers with the most restarts. The runtime counts the restarts in `attempt`.
    for c in sorted(containers, key=lambda c: -c.attempt)[:5]:
        print(f"  attempt {c.attempt:>4}  {c.state:<8} {c.pod_namespace}/{c.pod_name} [{c.name}]")

    # Show why the last run of the most restarted container ended. Show its last log lines.
    if containers:
        worst = max(containers, key=lambda c: c.attempt)
        status = node.cri.status(worst)
        if status is not None:
            print(f"{worst.pod_name} [{worst.name}]: {status.state}, exit {status.exit_code}, {status.reason!r}")
        print("  last log lines:", (node.cri.logs(worst, tail=3) or "").strip().splitlines())

    # Get the pods of the same node from the API.
    pods = node.pods()
    print(f"API: {len(pods)} pods scheduled here ({dict(Counter(p.state for p in pods))})")

    # Find the pods where the two sources do not agree. Compare the runtime UIDs.
    # The runtime UID is also correct for static pods.
    ready = {s.pod_uid for s in sandboxes if s.state == "ready"}
    no_sandbox = [p for p in pods if p.running and p.runtime_uid not in ready]
    orphans = ready - {p.runtime_uid for p in pods}
    print(f"running in the API without a ready sandbox: {[p.label for p in no_sandbox] or 'none'}")
    print(f"ready sandboxes the API does not know: {len(orphans)}")
    report("every running pod has a ready sandbox", not no_sandbox, node=node, evidence=[p.label for p in no_sandbox])

    # Show the sandbox and the containers of one pod.
    if pods:
        pod = pods[0]
        box = node.cri.sandbox(pod)
        print(
            f"{pod.label}: sandbox {box.id[:13] if box else None} ({box.state if box else '-'}), "
            f"created {box.created if box else '-'} s after the boot"
        )
        for c in node.cri.containers(pod=pod):
            print(f"  [{c.name}] {c.state}, attempt {c.attempt}, image {c.image}")
