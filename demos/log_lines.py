"""Show the log lines of the last 10 minutes of the pods of SELECTOR, each with its time: from the API, then
from the container runtime of the node (also when the API server is down). The demo changes nothing.

    python demos/log_lines.py
"""

import datetime
import logging

import ktest_api

NAMESPACE = "kube-system"
SELECTOR = "app=kindnet"  # the CNI of kind: it writes a line every 10 s
MINUTES = 10  # the lines of the last MINUTES minutes
TAIL = 5  # the last TAIL lines of each container
MAX_BYTES = 65536  # at most this many bytes of each log

log = logging.getLogger("log_lines")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # httpx logs each request at INFO
    since = datetime.datetime.now(datetime.UTC) - datetime.timedelta(minutes=MINUTES)
    with ktest_api.Platform() as api:
        for pod in api.k8s.pods(NAMESPACE, label_selector=SELECTOR):
            # From the API: the request has timestamps=true and sinceTime.
            lines = api.k8s.log_lines(NAMESPACE, pod.name, since=since, tail=TAIL, max_bytes=MAX_BYTES)
            if lines is None:
                log.info("%s: the pod is gone", pod.label)
                continue
            log.info("%s on %s: %d lines from the API (cut: %s)", pod.label, pod.node, len(lines), lines.truncated)
            for line in lines:
                log.info("  %s %s", line.time.isoformat(timespec="milliseconds"), line.text[:100])
            # From the container runtime of the node: crictl logs --timestamps --since.
            node = api.node(pod.node) if pod.node else None
            containers = node.cri.containers(pod=pod) if node else []
            for c in [c for c in containers if c.state == "running"][:1]:  # not an exited earlier run
                found = node.cri.log_lines(c, since=since, tail=TAIL, max_bytes=MAX_BYTES) if node else None
                log.info("  crictl: %d lines of the container %s", len(found or []), c.name)


if __name__ == "__main__":
    main()
