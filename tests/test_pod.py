"""Pod.from_raw against pods of the lab (Kubernetes 1.23): the owner, the node selector, the tolerations, the
containers with their requests and limits, and the states of a container that fails."""

import json
import unittest
from pathlib import Path
from typing import Any

from ktest_api import JSONError, Pod, PodContainer, Toleration

FIXTURES = Path(__file__).parent / "fixtures" / "k8s"
NOT_READY = Toleration("node.kubernetes.io/not-ready", "Exists", "", "NoExecute", 300)


def fixture(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text())


# A pod whose container is in CrashLoopBackOff after an OOM kill, and a pod that the scheduler cannot place.
CRASHING = {
    "metadata": {"name": "a", "namespace": "n"},
    "spec": {"containers": [{"name": "app", "image": "app:1", "resources": {"limits": {"memory": "64Mi"}}}]},
    "status": {
        "containerStatuses": [
            {
                "name": "app",
                "ready": False,
                "restartCount": 7,
                "state": {"waiting": {"reason": "CrashLoopBackOff"}},
                "lastState": {
                    "terminated": {"reason": "OOMKilled", "exitCode": 137, "finishedAt": "2026-12-20T10:00:00Z"}
                },
            }
        ]
    },
}
PENDING = {
    "metadata": {
        "name": "b",
        "namespace": "n",
        "ownerReferences": [{"kind": "ReplicaSet", "name": "x", "controller": False}],
    },
    "spec": {"containers": [{"name": "app", "image": "app:1"}], "tolerations": [{"key": "k", "value": "v"}]},
    "status": {
        "phase": "Pending",
        "conditions": [{"type": "PodScheduled", "status": "False", "message": "0/3 nodes are available"}],
    },
}


class PodTest(unittest.TestCase):
    def test_a_pod_pinned_to_a_node(self) -> None:
        pod = Pod.from_raw(fixture("pod-work-1.23.json"))
        self.assertEqual(pod.owner, "ReplicaSet/work-01-6b6d5546c5")
        self.assertEqual(pod.node_selector, {"kubernetes.io/hostname": "beelink"})
        self.assertEqual(pod.tolerations[0], NOT_READY)
        self.assertEqual((pod.qos_class, pod.priority_class, pod.unschedulable), ("Burstable", "", None))
        self.assertTrue(pod.start_time.startswith("2026-12-20T"))
        self.assertEqual(
            pod.containers,
            [PodContainer("pause", False, "registry.k8s.io/pause:3.10", True, 0, "running", "", None, "", None, "",
                          "1m", None, "4Mi", None)],
        )  # fmt: skip

    def test_a_pod_that_tolerates_the_control_plane(self) -> None:
        pod = Pod.from_raw(fixture("pod-backend-1.23.json"))
        self.assertEqual(pod.node_selector, {"kubernetes.io/hostname": "zima"})
        self.assertEqual(
            pod.tolerations[:2],
            [
                Toleration("node-role.kubernetes.io/master", "Exists", "", "NoSchedule", None),
                Toleration("node-role.kubernetes.io/control-plane", "Exists", "", "NoSchedule", None),
            ],
        )

    def test_a_daemonset_pod_with_init_containers(self) -> None:
        pod = Pod.from_raw(fixture("pod-multus-1.23.json"))
        self.assertEqual((pod.owner, pod.node_selector), ("DaemonSet/kube-multus-ds", {}))
        self.assertEqual(pod.tolerations[0], Toleration("", "Exists", "", "NoSchedule", None))
        self.assertEqual(
            [(c.name, c.init, c.state, c.reason, c.exit_code, c.restarts) for c in pod.containers],
            [
                ("install-multus-binary", True, "terminated", "Completed", 0, 86),
                ("generate-kubeconfig", True, "terminated", "Completed", 0, 86),
                ("kube-multus", False, "running", "", None, 85),
            ],
        )
        main = pod.containers[-1]
        self.assertEqual(
            (main.cpu_request, main.cpu_limit, main.memory_request, main.memory_limit), ("100m", "100m", "50Mi", "50Mi")
        )
        self.assertTrue(
            main.image.startswith("registry.example/multus-cni:20220315-thick@sha256:")
        )  # not the sha256 of the status

    def test_a_crashing_container(self) -> None:
        app = Pod.from_raw(CRASHING).containers[0]
        self.assertEqual(
            (app.state, app.reason, app.exit_code, app.ready, app.restarts),
            ("waiting", "CrashLoopBackOff", None, False, 7),
        )
        self.assertEqual(
            (app.last_reason, app.last_exit_code, app.last_finished_at), ("OOMKilled", 137, "2026-12-20T10:00:00Z")
        )
        self.assertEqual((app.memory_limit, app.memory_request, app.cpu_request), ("64Mi", None, None))

    def test_a_pod_that_the_scheduler_cannot_place(self) -> None:
        pod = Pod.from_raw(PENDING)
        self.assertEqual(pod.unschedulable, "0/3 nodes are available")
        self.assertIsNone(pod.owner)  # the owner is not the controller
        self.assertEqual(pod.tolerations, [Toleration("k", "Equal", "v", "", None)])
        self.assertEqual([(c.name, c.state, c.restarts) for c in pod.containers], [("app", "", 0)])  # no status yet

    def test_empty_and_wrong_fields(self) -> None:
        with self.assertRaises(JSONError):  # each API object has a name
            Pod.from_raw({})
        pod = Pod.from_raw({"metadata": {"name": "a"}})
        self.assertEqual((pod.owner, pod.node_selector, pod.tolerations, pod.containers), (None, {}, [], []))
        self.assertEqual((pod.start_time, pod.qos_class, pod.priority_class, pod.unschedulable), ("", "", "", None))
        for bad in (
            {"spec": {"tolerations": "x"}},
            {"spec": {"tolerations": [{"tolerationSeconds": "soon"}]}},
            {"spec": {"containers": [{"name": "a", "resources": {"limits": "x"}}]}},
            {"metadata": {"ownerReferences": {"kind": "x"}}},
        ):
            with self.subTest(bad=bad), self.assertRaises(JSONError):
                Pod.from_raw(bad)


if __name__ == "__main__":
    unittest.main()
