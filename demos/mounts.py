"""Show the mounts of each node: the count by filesystem type, and each bind mount of a single file over
a file (the root of the mount is not "/"). The demo changes nothing.

    python demos/mounts.py
"""

import collections
import logging

import ktest_api

log = logging.getLogger("mounts")

PATH = "/opt/cni/bin/portmap"  # a path to test: is a file mounted over it?


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # httpx logs each request at INFO
    # Platform() reads the kubeconfig and the inventory. It records nothing and changes nothing.
    with ktest_api.Platform() as api:
        for node in api.nodes:
            # mounts() runs `cat /proc/self/mountinfo` as the SSH user. The caller filters the list.
            mounts = node.mounts()
            kinds = collections.Counter(m.fstype for m in mounts)
            log.info("%s: %d mounts: %s", node.name, len(mounts), dict(kinds.most_common(5)))
            for m in mounts:
                if m.root != "/" and m.fstype not in ("cgroup", "cgroup2"):
                    log.info("%s: %s is mounted from %s:%s", node.name, m.mount_point, m.source, m.root)
            over = [m for m in mounts if m.mount_point == PATH]
            log.info("%s: a mount over %s: %s", node.name, PATH, "yes" if over else "no")


if __name__ == "__main__":
    main()
