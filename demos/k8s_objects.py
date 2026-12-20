"""The wrappers for core Kubernetes operations: make a namespace, set labels and annotations, and
scale a Deployment. Each change returns a Handle. At the end, the demo calls undo() on each: it
deletes the namespace and sets the old labels and annotations again.

    python3 demos/k8s_objects.py
"""

import sys

from lab import NODE, session

from ktest_api import Platform

NAMESPACE = "ktest-api-demo-objects"
LABEL, NOTE = "ktest-demo/role", "ktest-demo/note"


def node_values(platform: Platform, node: str) -> tuple[str | None, str | None]:
    """The values of the demo label and annotation on the node. None: the key is not there."""
    metadata = (platform.k8s.get("v1", "Node", node) or {}).get("metadata", {})
    labels, notes = metadata.get("labels", {}), metadata.get("annotations", {})
    return (str(labels[LABEL]) if LABEL in labels else None), (str(notes[NOTE]) if NOTE in notes else None)


with session() as api:
    api.k8s.delete("v1", "Namespace", NAMESPACE, wait="2m")  # the rest of an earlier run
    namespace = api.k8s.namespace(NAMESPACE)  # a Handle: undo() deletes the namespace and its objects

    # Any object can go to apply() as a full manifest.
    api.k8s.apply(
        {
            "apiVersion": "apps/v1",
            "kind": "Deployment",
            "metadata": {"name": "web", "namespace": NAMESPACE},
            "spec": {
                "replicas": 2,
                "selector": {"matchLabels": {"app": "web"}},
                "template": {
                    "metadata": {"labels": {"app": "web"}},
                    "spec": {"containers": [{"name": "pause", "image": "registry.k8s.io/pause:3.10"}]},
                },
            },
        }
    )
    api.wait.until(
        lambda: len(api.k8s.running_pods(NAMESPACE, selector="app=web")) == 2,
        timeout="3m",
        what="2 web pods run",
        status=lambda: f"{len(api.k8s.running_pods(NAMESPACE, selector='app=web'))} run",
    )
    print("2 web pods run")

    # Scale to 0 and wait until the pods are gone.
    api.k8s.scale("Deployment", "web", NAMESPACE, 0)
    api.wait.until(lambda: not api.k8s.pods(NAMESPACE, selector="app=web"), timeout="3m", what="the web pods stop")
    print("the web pods are gone")

    # Labels and annotations on the node. None removes a label. undo() sets the old values again.
    before = node_values(api, NODE)
    label = api.k8s.label("v1", "Node", NODE, {LABEL: "test"})
    note = api.k8s.annotate("v1", "Node", NODE, {NOTE: "a demo ran here"})
    print("label and annotation:", node_values(api, NODE))

    # The cleanup: the caller decides what to undo, and when.
    note.undo()
    label.undo()
    namespace.undo()  # it waits until the namespace is gone

    # Check that each undo brought the old state back.
    after = node_values(api, NODE)
    gone = api.k8s.get("v1", "Namespace", NAMESPACE) is None
    print(f"label and annotation: {after} (before: {before}): {'ok' if after == before else 'NOT REVERTED'}")
    print(f"namespace {NAMESPACE} is gone: {'ok' if gone else 'NOT REVERTED'}")
    if after != before or not gone:
        sys.exit(1)
