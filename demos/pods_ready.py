"""Wait until the DNS pods of the cluster are ready, then read one of them by its name, and a pod that does
not exist. The demo changes nothing.

    python demos/pods_ready.py
"""

import logging

import ktest_api

log = logging.getLogger("pods_ready")

NAMESPACE = "kube-system"
SELECTOR = "k8s-app=kube-dns"  # the label of the DNS pods (CoreDNS) in most clusters
MIN_COUNT = 1  # the wait needs at least this many pods: no match is not a success


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # httpx logs each request at INFO
    with ktest_api.Platform() as api:
        # Each 5 s, the wait reads a new list of the pods. Each 60 s, the log shows the summary.
        # check=False: the demo gets the result also when the time runs out.
        result = api.wait.pods_ready(NAMESPACE, label_selector=SELECTOR, min_count=MIN_COUNT, timeout="2m", check=False)
        log.info("ready: %s after %.0f s: %s", result.ok, result.elapsed, result.state.get("summary"))
        for row in result.state.get("not_ready", []):
            log.info("  not ready: %s", row)  # the namespace, the name, the state and the containers that are not ready

        # pod() reads one pod by its name. None: the pod does not exist.
        for p in api.k8s.pods(NAMESPACE, label_selector=SELECTOR, limit=1):
            found = api.k8s.pod(NAMESPACE, p.name)
            if found is not None:
                log.info(
                    "%s on %s: %s, ready %s, restarts %d",
                    found.label,
                    found.node,
                    found.state,
                    found.ready,
                    found.restarts,
                )
        log.info("a pod that does not exist: %s", api.k8s.pod(NAMESPACE, "ktest-api-demo-no-such-pod"))


if __name__ == "__main__":
    main()
