"""Show where each pod can run and why a container fails: the owner, the node selector, the tolerations of
the pod, and the state, the last exit and the limits of each container. Then show the rollout and the node
selector of each Deployment. The demo changes nothing.

    python demos/pod_detail.py
"""

import logging

import ktest_api


log = logging.getLogger("pod_detail")

NAMESPACE = None  # None: the pods of all namespaces


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # httpx logs each request at INFO
    # Platform() reads the kubeconfig and the inventory. It records nothing and changes nothing.
    with ktest_api.Platform() as api:
        for pod in api.k8s.pods(NAMESPACE):
            log.info("%s on %s: %s, owner %s, qos %s", pod.label, pod.node, pod.state, pod.owner, pod.qos_class)
            if pod.node_selector:
                log.info("  node selector: %s", pod.node_selector)
            if pod.unschedulable is not None:
                log.info("  not scheduled: %s", pod.unschedulable)
            # The tolerations of the control plane tell that the pod can also run there.
            keys = [t.key for t in pod.tolerations if t.effect == "NoSchedule" and t.key]
            if keys:
                log.info("  tolerates: %s", ", ".join(keys))
            for c in pod.containers:
                if c.restarts or c.state != "running":
                    log.info(
                        "  %s%s: %s %s, %d restarts, last %s (exit %s), memory limit %s",
                        "init " if c.init else "",
                        c.name,
                        c.state,
                        c.reason,
                        c.restarts,
                        c.last_reason or "-",
                        c.last_exit_code,
                        c.memory_limit,
                    )
        # The rollout of each Deployment, and the nodes of its pods.
        for w in api.k8s.workloads("Deployment", NAMESPACE):
            log.info(
                "%s %s/%s: %d of %d ready, nodes %s",
                w.kind,
                w.namespace,
                w.name,
                w.ready,
                w.desired,
                w.node_selector or "any",
            )


if __name__ == "__main__":
    main()
