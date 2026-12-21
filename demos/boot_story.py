"""Show the current boot of the node. The milestones are in seconds since the boot: kernel to
userspace, containerd, kubelet, the first pod sandboxes. The demo groups the errors of kubelet by
their source. It shows the same data for the previous boot. The demo changes nothing.

    python demos/boot_story.py
"""

import logging
import os

import ktest_api

NODE = os.environ.get("KTEST_NODE", "beelink")

# kubelet logs "E1207 10:01:02.123456  1234 kuberuntime_manager.go:123] ...". Group by the Go file.
SOURCE = r"\s(\w+\.go):\d+\]"

log = logging.getLogger("boot_story")


def errors(journal: ktest_api.Journal) -> str:
    """The number of errors and the four sources with the most errors."""
    top = sorted(journal.groups.items(), key=lambda kv: -kv[1])[:4]
    return f"{len(journal.entries)} errors" + (": " + ", ".join(f"{f} x{n}" for f, n in top) if top else "")


def at(value: float | None) -> str:
    """A time in seconds since the boot, or "-" if there is no time."""
    return f"{value:7.1f}s" if value is not None else "      -"


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # httpx logs each request at INFO
    with ktest_api.Platform() as api:
        node = api.node(NODE)
        if node is None:
            raise SystemExit(f"no node {NODE} in the inventory")
        tl = node.systemd.boot_timeline(
            units=["containerd.service", "kubelet.service"], processes=["kubelet", "containerd-shim", "flanneld"]
        )
        sandboxes = node.journal.entries(units=["containerd.service"], match="RunPodSandbox")
        first_sandbox = sandboxes.first if sandboxes else None  # None: the boot is not in the journal

        log.info("%s: boot %s, up %.1f h", node.name, tl.boot_id[:8], tl.uptime / 3600)
        log.info("  userspace started      %s", at(tl.userspace))
        for name in ("containerd.service", "kubelet.service"):
            unit = tl.units.get(name)
            if unit:
                log.info("  %-22s %s  (%d restarts since)", name, at(unit.active), unit.restarts)
        log.info("  first pod sandbox      %s", at(first_sandbox))
        for name, started in tl.processes.items():
            log.info("  oldest %-15s %s", name, at(started))
        log.info("  boot finished          %s", at(tl.boot_finished))

        for boot, label in ((0, "this boot"), (-1, "previous boot")):
            kubelet = node.journal.entries(units=["kubelet.service"], boot=boot, match=r"^E\d{4} ", group=SOURCE)
            kernel = node.journal.entries(kernel=True, boot=boot, match=r"(?i)\b(error|fail|warn)")
            if kubelet is None or kernel is None:  # the journal has no previous boot
                log.info("  %s: not in the journal", label)
                continue
            log.info("  %s: kubelet %s; kernel %d warnings/errors", label, errors(kubelet), len(kernel.entries))
            for e in kernel.entries[:3]:
                log.info("      %8.1fs  %s", e.t, e.message[:100])

        kubelet_unit = tl.units.get("kubelet.service")
        if kubelet_unit is not None and kubelet_unit.active_state == "active":
            log.info("ok: kubelet is active in this boot [%s]", node.name)
        else:
            log.error("FAIL: kubelet is not active in this boot [%s]", node.name)


if __name__ == "__main__":
    main()
