"""The wrappers for core Kubernetes operations: make a namespace, set labels and annotations, and
scale a Deployment. Each change returns a Handle. At the end, the demo calls undo() on the
annotation, the label and the namespace. It sets the old values again and deletes the namespace
with the Deployment. The demo deletes its namespace at the start (the rest of an earlier run).

    python demos/k8s_objects.py
"""

import logging
import os
import sys

import ktest_api

NODE = os.environ.get("KTEST_NODE", "beelink")
NAMESPACE = "ktest-api-demo-objects"
LABEL, NOTE = "ktest-demo/role", "ktest-demo/note"

log = logging.getLogger("k8s_objects")


def node_values(api: ktest_api.Platform, node: str) -> tuple[str | None, str | None]:
    """The values of the demo label and annotation on the node. None: the key is not there."""
    status = api.k8s.node(node, raw=True)
    metadata = (status.raw or {}).get("metadata", {}) if status else {}
    label, note = metadata.get("labels", {}).get(LABEL), metadata.get("annotations", {}).get(NOTE)
    return (None if label is None else str(label)), (None if note is None else str(note))


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # httpx logs each request at INFO
    with ktest_api.Platform() as api:
        api.k8s.delete("v1", "Namespace", NAMESPACE, wait="2m", ignore_not_found=True)  # the rest of an earlier run
        namespace = api.k8s.create_namespace(NAMESPACE)  # a Handle: undo() deletes the namespace and its objects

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
            lambda: len(api.k8s.running_pods(NAMESPACE, label_selector="app=web")) == 2,
            timeout="3m",
            what="2 web pods run",
            status=lambda: f"{len(api.k8s.running_pods(NAMESPACE, label_selector='app=web'))} run",
        )
        log.info("2 web pods run")

        # Scale to 0 and wait until the pods are gone.
        api.k8s.scale("Deployment", "web", NAMESPACE, 0)
        api.wait.until(
            lambda: not api.k8s.pods(NAMESPACE, label_selector="app=web"), timeout="3m", what="the web pods stop"
        )
        log.info("the web pods are gone")

        # Labels and annotations on the node. None removes a label. undo() sets the old values again.
        before = node_values(api, NODE)
        label = api.k8s.set_labels("v1", "Node", NODE, {LABEL: "test"})
        note = api.k8s.set_annotations("v1", "Node", NODE, {NOTE: "a demo ran here"})
        log.info("label and annotation: %s", node_values(api, NODE))

        # The cleanup: the caller decides what to undo, and when.
        note.undo()
        label.undo()
        namespace.undo()  # it waits until the namespace is gone

        # Check that each undo brought the old state back.
        after = node_values(api, NODE)
        gone = api.k8s.get("v1", "Namespace", NAMESPACE) is None
        if after == before:
            log.info("ok: the label and the annotation have their old values: %s", after)
        else:
            log.error("FAIL: the label and the annotation are %s, before: %s", after, before)
        if gone:
            log.info("ok: namespace %s is gone", NAMESPACE)
        else:
            log.error("FAIL: namespace %s is still there", NAMESPACE)
        if after != before or not gone:
            sys.exit(1)


if __name__ == "__main__":
    main()
