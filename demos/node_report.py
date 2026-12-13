"""A short report of a node, from SSH and the Kubernetes API together: the OS, the kernel, kubelet
and containerd, the data of the API (conditions, capacity), the state of its pods, the pressure
stall information and the failed units. The demo changes nothing.

    python3 demos/node_report.py
"""

from collections import Counter

from lab import NODE, config, report

from ktest_api import Json, connect

with connect(config()) as api:
    node = api.node(NODE)

    # One SSH round trip for the data of the node.
    host = node.run(
        ". /etc/os-release; echo \"$PRETTY_NAME\"; uname -r; cut -d' ' -f1 /proc/uptime; nproc; "
        "awk '/MemTotal/ {print int($2/1024)}' /proc/meminfo; "
        "containerd --version | awk '{print $3}'; stat -fc %T /sys/fs/cgroup",
        check=True,
    ).stdout.splitlines()
    os_name, kernel, uptime, cpus, mem_mb, containerd, cgroupfs = host
    cgroup = "v2" if cgroupfs == "cgroup2fs" else "v1"

    # The data of the API for the same node. A typed accessor reads each field.
    obj = node.k8s_object() or Json()
    kubelet = obj.str("status", "nodeInfo", "kubeletVersion", default="?")
    conditions = {c.str("type"): c.str("status") for c in obj.objs("status", "conditions")}
    allocatable = obj.obj("status", "allocatable")

    pods = node.pods()
    states = Counter(p.state for p in pods)
    restarting = sorted((p for p in pods if p.restarts), key=lambda p: -p.restarts)[:5]

    # /proc/pressure: the part of the last 10 s in which some task waited for the resource.
    pressure = {}
    for resource in ("cpu", "memory", "io"):
        line = node.file(f"/proc/pressure/{resource}") or ""
        pressure[resource] = line.split("avg10=")[1].split()[0] if "avg10=" in line else "n/a"

    timeline = node.boot_timeline(units=["containerd.service", "kubelet.service"])

    print(f"{node.name} ({node.address})")
    print(f"  {os_name}, kernel {kernel}, cgroup {cgroup}, up {float(uptime) / 3600:.1f} h")
    print(
        f"  {cpus} CPUs, {int(mem_mb) / 1024:.1f} GiB; allocatable {allocatable.str('cpu', default='?')} CPU, "
        f"{allocatable.str('pods', default='?')} pods"
    )
    print(f"  kubelet {kubelet}, containerd {containerd}")
    print("  conditions: " + ", ".join(f"{k}={v}" for k, v in sorted(conditions.items())))
    for name, unit in timeline.units.items():
        print(
            f"  {name}: {unit.active_state}/{unit.sub_state}, {unit.restarts} restarts,"
            f" active at {unit.active}s since boot"
        )
    print(f"  failed units: {', '.join(timeline.failed) or 'none'}")
    print("  pressure (avg10 %): " + ", ".join(f"{k} {v}" for k, v in pressure.items()))
    print(f"  {len(pods)} pods: " + ", ".join(f"{n} {s}" for s, n in states.most_common()))
    for p in restarting:
        print(f"    {p.restarts:>4} restarts  {p.namespace}/{p.name}")

    report("node Ready", conditions.get("Ready") == "True", node=node, evidence=conditions)
    report("no failed units", not timeline.failed, severity="warn", node=node, evidence=list(timeline.failed))
