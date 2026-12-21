"""Ask the DNS server of a pod on each node: a name that exists and a name that does not exist. The demo
sends DNS queries and changes nothing. Each node needs dig (the Debian package bind9-dnsutils).

    python demos/pod_dns.py [namespace]

The demo uses the first running pod of the namespace (default "kube-system") on each node.
A pod with dnsPolicy Default (for example coredns) has the DNS server of its node, not the cluster DNS.
Thus the cluster names give NXDOMAIN there. answer.server shows the server.
"""

import logging
import sys

import ktest_api

log = logging.getLogger("pod_dns")

NAMES = ("kubernetes.default.svc.cluster.local", "no-such-name.default.svc.cluster.local")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # httpx logs each request at INFO
    namespace = sys.argv[1] if len(sys.argv) > 1 else "kube-system"
    with ktest_api.Platform() as api:
        first: dict[str, ktest_api.Pod] = {}
        for pod in api.k8s.running_pods(namespace):
            if pod.node:
                first.setdefault(pod.node, pod)
        for node, pod in sorted(first.items()):
            for name in NAMES:
                # dns() is a measurement: NXDOMAIN and no reply ("timeout") are data in the answer.
                answer = api.pod_netns(pod).dns(name)
                log.info(
                    "%s %s: %s from %s: %s %s (%s ms)",
                    node,
                    pod.label,
                    name,
                    answer.server,
                    answer.rcode,
                    answer.answers,
                    answer.time_ms,
                )


if __name__ == "__main__":
    main()
