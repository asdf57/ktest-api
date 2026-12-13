"""The wrappers for core Kubernetes operations: make a namespace, set labels and annotations, and
scale a Deployment. Each change returns a Handle. At the end, the demo calls undo() on each: it
deletes the namespace and sets the old labels and annotations again.

    python3 demos/k8s_objects.py
"""

from lab import NODE, config

from ktest_api import Json, connect

NAMESPACE = "ktest-api-demo-objects"

with connect(config()) as api:
    api.k8s.delete("v1", "Namespace", NAMESPACE, wait="2m")  # the rest of an earlier run
    namespace = api.k8s.namespace(NAMESPACE)  # a Handle: undo() deletes the namespace and its objects

    # Any object can go to apply() as a full manifest.
    api.k8s.apply({
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {
            "name": "web",
            "namespace": NAMESPACE
        },
        "spec": {
            "replicas": 2,
            "selector": {
                "matchLabels": {
                    "app": "web"
                }
            },
            "template": {
                "metadata": {
                    "labels": {
                        "app": "web"
                    }
                },
                "spec": {
                    "containers": [{
                        "name": "pause",
                        "image": "registry.k8s.io/pause:3.10"
                    }]
                }
            },
        },
    })
    api.wait.until(lambda: len(api.k8s.running_pods(NAMESPACE, selector="app=web")) == 2,
                   timeout="3m",
                   what="2 web pods run",
                   status=lambda: f"{len(api.k8s.running_pods(NAMESPACE, selector='app=web'))} run")
    print("2 web pods run")

    # Scale to 0 and wait until the pods are gone.
    api.k8s.scale("Deployment", "web", NAMESPACE, 0)
    api.wait.until(lambda: not api.k8s.pods(NAMESPACE, selector="app=web"), timeout="3m", what="the web pods stop")
    print("the web pods are gone")

    # Labels and annotations on the node. None removes a label. undo() sets the old values again.
    label = api.k8s.label("v1", "Node", NODE, {"ktest-demo/role": "test"})
    note = api.k8s.annotate("v1", "Node", NODE, {"ktest-demo/note": "a demo ran here"})
    metadata = (api.k8s.get("v1", "Node", NODE) or Json()).obj("metadata")
    print("label:",
          metadata.obj("labels").str("ktest-demo/role"), "| annotation:",
          metadata.obj("annotations").str("ktest-demo/note"))

    # The cleanup: the caller decides what to undo, and when.
    note.undo()
    label.undo()
    namespace.undo()
