"""Shows the current boot of the node. It shows the milestones in seconds since the boot (kernel to
userspace, containerd, kubelet, the first pod sandboxes). It groups the errors of kubelet by their
source. It shows the same data for the previous boot. The demo changes nothing.

    python3 demos/boot_story.py
"""

from lab import NODE, session, report

from ktest_api import Journal

# kubelet logs "E1207 10:01:02.123456  1234 kuberuntime_manager.go:123] ...". Group by the Go file.
SOURCE = r"\s(\w+\.go):\d+\]"


def errors(journal: Journal) -> str:
    top = sorted(journal.groups.items(), key=lambda kv: -kv[1])[:4]
    return f"{journal.matched} errors" + (": " + ", ".join(f"{f} x{n}" for f, n in top) if top else "")


with session() as api:
    node = api.node(NODE)
    tl = node.systemd.boot_timeline(
        units=["containerd.service", "kubelet.service"], processes=["kubelet", "containerd-shim", "flanneld"]
    )
    first_sandbox = node.journal.entries(units=["containerd.service"], grep="RunPodSandbox", max_entries=1).first

    def at(value: float | None) -> str:
        return f"{value:7.1f}s" if value is not None else "      -"

    print(f"{node.name}: boot {tl.boot_id[:8]}, up {tl.uptime / 3600:.1f} h")
    print(f"  userspace started      {at(tl.userspace)}")
    for name in ("containerd.service", "kubelet.service"):
        unit = tl.units.get(name)
        if unit:
            print(f"  {name:<22} {at(unit.active)}  ({unit.restarts} restarts since)")
    print(f"  first pod sandbox      {at(first_sandbox)}")
    for name, started in tl.processes.items():
        print(f"  oldest {name:<15} {at(started)}")
    print(f"  boot finished          {at(tl.boot_finished)}")

    for boot, label in ((0, "this boot"), (-1, "previous boot")):
        kubelet = node.journal.entries(units=["kubelet.service"], boot=boot, grep=r"^E\d{4} ", group=SOURCE)
        kernel = node.journal.entries(kernel=True, boot=boot, grep=r"(?i)\b(error|fail|warn)", max_entries=3)
        print(f"  {label}: kubelet {errors(kubelet)}; kernel {kernel.matched} warnings/errors")
        for e in kernel.entries:
            print(f"      {e.t:8.1f}s  {e.message[:100]}")

    report(
        "kubelet active this boot",
        (u := tl.units.get("kubelet.service")) is not None and u.active_state == "active",
        node=node,
    )
