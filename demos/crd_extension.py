"""Use a cluster extension: ktest_api.ext.shields wraps Shields, a product on the cluster.

A Shield is a custom resource. spec.protect is the requested state. The controller of the product
sets status.protected. The demo makes two Shields, one with protect false. Then it sets protect to true
and waits until the controller protects it. The demo deletes its namespace at the start (the rest of
an earlier run) and at the end.

The product must be installed. make kind in ktest installs it on the kind cluster
(hack/shields.yaml in ktest).

    python3 demos/crd_extension.py
"""

from lab import config, report

from ktest_api import JSONInput, connect
from ktest_api.ext.shields import API_VERSION, KIND, Shields

NAMESPACE = "ktest-api-demo-shields"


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

        api.k8s.delete("v1", "Namespace", NAMESPACE, wait="2m")  # the rest of an earlier run
        namespace = api.k8s.namespace(NAMESPACE)
        try:
            api.k8s.apply([shield("a", NAMESPACE, True), shield("b", NAMESPACE, False)])
            api.wait.until(lambda: len([o for o in shields.objects(NAMESPACE) if o.has("status")]) == 2,
                           timeout=60,
                           interval=1,
                           what="the controller sees both shields")
            first = shields.expect_all_protected(NAMESPACE)
            print(f"before the change: ok={first.ok}, evidence={first.evidence}")  # b is not protected

            api.k8s.patch(API_VERSION, KIND, "b", {"spec": {"protect": True}}, namespace=NAMESPACE)
            api.wait.until(lambda: shields.expect_all_protected(NAMESPACE),
                           timeout=60,
                           interval=1,
                           what="all shields protected")
            result = shields.expect_all_protected(NAMESPACE)
            report(result.name, result.ok, evidence=result.evidence)
            for p in shields.pods():
                print(f"controller pod {p.name} runs on {p.host}")
        finally:
            namespace.undo()  # deletes the namespace and the shields in it


main()
