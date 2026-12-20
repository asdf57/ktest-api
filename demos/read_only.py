"""A read-only Kubernetes client. The questions work. An action raises ReadOnlyError and sends
nothing to the API. The demo changes nothing.

    python demos/read_only.py
"""

import logging
import os

import ktest_api

NODE = os.environ.get("KTEST_NODE", "beelink")

log = logging.getLogger("read_only")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # httpx logs each request at INFO
    with ktest_api.Platform(read_only=True) as api:
        log.info("%d nodes, %d pods in kube-system", len(api.k8s.nodes()), len(api.k8s.pods("kube-system")))
        try:
            api.k8s.cordon(NODE)
        except ktest_api.ReadOnlyError as e:
            log.info("refused: %s", e)


if __name__ == "__main__":
    main()
