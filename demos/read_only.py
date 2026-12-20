"""A read-only Kubernetes client. The questions work. An action raises ReadOnlyError and sends
nothing to the API. The demo changes nothing.

    python demos/read_only.py
"""

import logging
import os

import ktest_api

KUBECONFIG = os.environ.get("KUBECONFIG")
NODE = os.environ.get("KTEST_NODE", "beelink")

log = logging.getLogger("read_only")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    k8s = ktest_api.Kubernetes(KUBECONFIG, read_only=True)
    log.info("%d nodes, %d pods in kube-system", len(k8s.nodes()), len(k8s.pods("kube-system")))
    try:
        k8s.cordon(NODE)
    except ktest_api.ReadOnlyError as e:
        log.info("refused: %s", e)


if __name__ == "__main__":
    main()
