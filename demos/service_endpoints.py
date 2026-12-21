"""Show the Services of a namespace and their endpoints: the count of ready endpoints, and each endpoint
that is not ready, with its node and its pod. The demo changes nothing.

    python demos/service_endpoints.py
"""

import logging

import ktest_api


log = logging.getLogger("service_endpoints")

NAMESPACE = "kube-system"  # the namespace of the Services


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # httpx logs each request at INFO
    # Kubernetes() reads the kubeconfig. The demo needs no nodes.
    k8s = ktest_api.Kubernetes()
    for obj in k8s.list("v1", "Service", namespace=NAMESPACE):
        name = obj.get("metadata", {}).get("name", "")
        # service_endpoints() reads the Service and its EndpointSlices. None: the Service is gone now.
        found = k8s.service_endpoints(NAMESPACE, name)
        if found is None:
            continue
        ready = [e for e in found.endpoints if e.ready]
        ports = ", ".join(f"{p.port}/{p.protocol}" for p in found.ports)
        log.info(
            "%s: %s %s (%s): %d of %d endpoints ready",
            found.name,
            found.type,
            found.cluster_ip,
            ports,
            len(ready),
            len(found.endpoints),
        )
        for e in found.endpoints:
            if not e.ready:
                log.info("  not ready: %s on %s (pod %s, terminating %s)", e.ip, e.node, e.pod, e.terminating)


if __name__ == "__main__":
    main()
