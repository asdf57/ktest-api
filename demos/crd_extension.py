"""Use a client for a product on the cluster: ktest_api.shields wraps Shields.

A Shield is a custom resource. spec.protect is the requested state. The controller of the product
sets status.protected. The demo makes two Shields, one with protect false. Then it sets protect to
true and waits until the controller protects it. The demo deletes its namespace at the start (the
rest of an earlier run) and at the end.

The product must be installed. make kind in ktest installs it on the kind cluster
(hack/shields.yaml in ktest).

    python demos/crd_extension.py
"""

import logging
import os

from typing import Any

import ktest_api
from ktest_api.shields import API_VERSION, KIND, Shields

INVENTORY = os.environ.get("KTEST_INVENTORY", "/homelab/inventory/inventory.yaml")
SSH_KEY = os.environ.get("KTEST_SSH_KEY", "~/.ssh/id_ansible_mgmt") or None
NAMESPACE = "ktest-api-demo-shields"

log = logging.getLogger("crd_extension")


def shield(name: str, namespace: str, protect: bool) -> dict[str, Any]:
    return {
        "apiVersion": API_VERSION,
        "kind": KIND,
        "metadata": {"name": name, "namespace": namespace},
        "spec": {"protect": protect},
    }


def log_result(result: ktest_api.Expectation) -> None:
    """Log the result of an expectation: ok, or FAIL with the evidence."""
    if result.ok:
        log.info("ok: %s", result.name)
    else:
        log.error("FAIL: %s: %s", result.name, result.evidence)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    with ktest_api.Platform(inventory=INVENTORY, ssh_key=SSH_KEY) as api:
        shields = Shields(api)
        if not shields.installed():
            raise SystemExit("Shields is not installed: make kind in ktest installs it (hack/shields.yaml)")
        log_result(shields.expect_controller_running())

        api.k8s.delete("v1", "Namespace", NAMESPACE, wait="2m", ignore_not_found=True)  # the rest of an earlier run
        namespace = api.k8s.namespace(NAMESPACE)
        try:
            api.k8s.apply([shield("a", NAMESPACE, True), shield("b", NAMESPACE, False)])
            api.wait.until(
                lambda: len([o for o in shields.objects(NAMESPACE) if o.protected is not None]) == 2,
                timeout=60,
                interval=1,
                what="the controller sees both shields",
            )
            first = shields.expect_all_protected(NAMESPACE)  # b is not protected
            log.info("before the change: ok=%s, evidence=%s", first.ok, first.evidence)

            api.k8s.patch(API_VERSION, KIND, "b", {"spec": {"protect": True}}, namespace=NAMESPACE)
            api.wait.until(
                lambda: shields.expect_all_protected(NAMESPACE), timeout=60, interval=1, what="all shields protected"
            )
            log_result(shields.expect_all_protected(NAMESPACE))
            for p in shields.pods():
                log.info("controller pod %s runs on %s", p.name, p.node)
        finally:
            namespace.undo()  # deletes the namespace and the shields in it


if __name__ == "__main__":
    main()
