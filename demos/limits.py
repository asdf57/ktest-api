"""A client with limits. The questions work. These calls raise Refused, and nothing is sent:
- a Kubernetes action and a node action (reboot);
- a kind that the limits do not have;
- a file or a certificate outside the allowed paths.
The demo changes nothing.

    python demos/limits.py
"""

import logging
import os

import ktest_api

NODE = os.environ.get("KTEST_NODE", "beelink")

LIMITS = ktest_api.Limits(
    read_only=True,
    kinds=frozenset({"Node", "Pod"}),
    allowed_file_paths=("/etc/hostname", "/etc/hosts", "/proc/sys/net/*"),
    allowed_certificate_paths=("/etc/kubernetes/pki/*.crt",),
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
        pods = api.k8s.pods("kube-system", limit=3)
        log.info("%d nodes, %d pods in kube-system (truncated: %s)", len(api.k8s.nodes()), len(pods), pods.truncated)
        node = api.node(NODE)
        if node is None:
            raise SystemExit(f"no node {NODE} in the inventory")
        hostname = node.file("/etc/hostname")
        log.info("hostname: %s", hostname.text.strip() if hostname else "missing")
        journal = node.journal.entries()
        log.info("journal: %d entries (at most 100, truncated: %s)", journal.matched, journal.truncated)
        ca = node.certificate("/etc/kubernetes/pki/ca.crt")
        log.info("ca.crt: %s", f"ends {ca.not_after:.0f}" if ca else "missing")
        refused = [
            lambda: api.k8s.cordon(NODE),
            node.reboot,  # read_only: refused before SSH
            lambda: api.k8s.list("v1", "Secret", "kube-system"),
            lambda: node.file("/etc/shadow"),
            lambda: node.file("/root/.bashrc"),
            lambda: node.file("/etc/kubernetes/pki/ca.crt"),  # a certificate path is not a file path
            lambda: node.certificate("/etc/kubernetes/pki/ca.key"),
        ]
        for call in refused:
            try:
                call()
            except ktest_api.Refused as e:
                log.info("refused: %s", e)


if __name__ == "__main__":
    main()
