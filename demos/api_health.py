"""Show the health of the API server: readyz, livez and each check that fails. The demo changes nothing.

python demos/api_health.py
"""

import logging

import ktest_api

log = logging.getLogger("api_health")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    # Platform() reads the kubeconfig and the inventory. It records nothing and changes nothing.
    with ktest_api.Platform() as api:
        # health() sends two fixed GETs: /readyz?verbose and /livez?verbose. A failed check is an answer.
        health = api.k8s.health()
        log.info("%s: ready %s, live %s, %d checks", api.k8s.host, health.ready, health.live, len(health.checks))
        for check in health.checks:
            if not check.ok:
                log.info("  %s %s failed: %s", check.endpoint, check.name, check.reason)


if __name__ == "__main__":
    main()
