"""Use a cluster extension: ktest_api.ext.shields wraps Shields, a product on the cluster.

A Shield is a custom resource. spec.protect is the requested state. The controller of the product
sets status.protected. The demo makes two Shields, one with protect false. Then it sets protect to true
and waits until the controller protects it. At the end, the session deletes the namespace and the
Shields in it.

The product must be installed. make kind in ktest installs it on the kind cluster
(hack/shields.yaml in ktest).

    python3 demos/crd_extension.py
"""

import secrets

from lab import config, report

from ktest_api import JSONInput, connect
from ktest_api.ext.shields import API_VERSION, KIND, Shields


def shield(name: str, namespace: str, protect: bool) -> dict[str, JSONInput]:
    return {
        "apiVersion": API_VERSION,
        "kind": KIND,
        "metadata": {
            "name": name,
            "namespace": namespace
        },
        "spec": {
            "protect": protect
        }
    }


def main() -> None:
    with connect(config()) as api:
        shields = Shields(api)
        if not shields.installed():
            raise SystemExit("Shields is not installed: make kind in ktest installs it (hack/shields.yaml)")
        running = shields.expect_controller_running()
        report(running.name, running.ok, evidence=running.evidence)

        namespace = api.k8s.namespace("ktest-demo-" + secrets.token_hex(2))
        api.k8s.apply([shield("a", namespace, True), shield("b", namespace, False)])
        api.wait.until(lambda: len([o for o in shields.objects(namespace) if o.has("status")]) == 2,
                       timeout=60,
                       interval=1,
                       what="the controller sees both shields")
        first = shields.expect_all_protected(namespace)
        print(f"before the change: ok={first.ok}, evidence={first.evidence}")  # b is not protected

        api.k8s.patch(API_VERSION, KIND, "b", {"spec": {"protect": True}}, undo=False, namespace=namespace)
        api.wait.until(lambda: shields.expect_all_protected(namespace),
                       timeout=60,
                       interval=1,
                       what="all shields protected")
        result = shields.expect_all_protected(namespace)
        report(result.name, result.ok, evidence=result.evidence)
        for p in shields.pods():
            print(f"controller pod {p.name} runs on {p.host}")


main()
