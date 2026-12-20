"""A client with limits. The questions work. An action, a kind that the limits do not have and a file
outside the allowed paths raise Refused. Nothing is sent then. The demo changes nothing.

    python demos/limits.py
"""

import logging
import os

import ktest_api

NODE = os.environ.get("KTEST_NODE", "beelink")

LIMITS = ktest_api.Limits(
    read_only=True,
    kinds=frozenset({"Node", "Pod"}),
    allowed_file_paths=("/etc/", "/proc/sys/"),
    exclude_file_paths=("/etc/shadow*",),
    max_file_bytes=4096,
    max_items=50,
    max_entries=100,
    max_log_bytes=65536,
)

log = logging.getLogger("limits")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # httpx logs each request at INFO
    with ktest_api.Platform(limits=LIMITS) as api:
        log.info("%d nodes, %d pods in kube-system", len(api.k8s.nodes()), len(api.k8s.pods("kube-system")))
        node = api.node(NODE)
        if node is None:
            raise SystemExit(f"no node {NODE} in the inventory")
        hostname = node.file("/etc/hostname")
        log.info("hostname: %s", hostname.text.strip() if hostname else "missing")
        log.info("journal: %d entries (at most 100)", node.journal.entries(max_entries=None).matched)
        refused = [
            lambda: api.k8s.cordon(NODE),
            lambda: api.k8s.list("v1", "Secret", "kube-system"),
            lambda: node.file("/etc/shadow"),
            lambda: node.file("/root/.bashrc"),
        ]
        for call in refused:
            try:
                call()
            except ktest_api.Refused as e:
                log.info("refused: %s", e)


if __name__ == "__main__":
    main()
