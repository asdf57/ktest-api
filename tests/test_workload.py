"""Workload and Event read the API objects of each kind the same way."""

import unittest

from ktest_api import Event, Workload


class WorkloadTest(unittest.TestCase):
    def test_a_deployment_that_rolled_out(self) -> None:
        raw = {
            "kind": "Deployment",
            "metadata": {"name": "web", "namespace": "ns", "generation": 3},
            "spec": {"replicas": 2, "template": {"spec": {"nodeSelector": {"kubernetes.io/hostname": "beelink"}}}},
            "status": {"observedGeneration": 3, "readyReplicas": 2, "updatedReplicas": 2, "availableReplicas": 2},
        }
        w = Workload.from_raw(raw, raw=True)
        self.assertEqual(w.node_selector, {"kubernetes.io/hostname": "beelink"})
        self.assertEqual((w.kind, w.namespace, w.name, w.desired, w.ready), ("Deployment", "ns", "web", 2, 2))
        self.assertTrue(w.rolled_out)
        self.assertIs(w.raw, raw)
        self.assertIsNone(Workload.from_raw(raw).raw)

    def test_a_daemonset_in_rollout(self) -> None:
        raw = {
            "kind": "DaemonSet",
            "metadata": {"name": "ds", "namespace": "ns", "generation": 2},
            "status": {
                "observedGeneration": 2,
                "desiredNumberScheduled": 3,
                "numberReady": 3,
                "updatedNumberScheduled": 2,
                "numberAvailable": 3,
            },
        }
        w = Workload.from_raw(raw)
        self.assertEqual((w.desired, w.updated, w.node_selector), (3, 2, {}))
        self.assertFalse(w.rolled_out)

    def test_a_new_spec_that_the_controller_has_not_seen(self) -> None:
        raw = {
            "kind": "Deployment",
            "metadata": {"name": "web", "generation": 2},
            "spec": {"replicas": 0},
            "status": {},
        }
        self.assertFalse(Workload.from_raw(raw).rolled_out)

    def test_an_event(self) -> None:
        e = Event.from_raw(
            {"metadata": {"name": "e"}, "type": "Warning", "reason": "BackOff", "eventTime": "2026-12-20T10:00:00Z"}
        )
        self.assertEqual(
            (e.type, e.reason, e.time, e.count, e.name), ("Warning", "BackOff", "2026-12-20T10:00:00Z", 1, "")
        )

    def test_an_event_of_the_events_api_with_a_series(self) -> None:
        # The form of a repeated events.k8s.io/v1 event (the scheduler) in the core/v1 API: no lastTimestamp
        # and no count, but a series.
        e = Event.from_raw(
            {
                "metadata": {"name": "e"},
                "type": "Warning",
                "reason": "FailedScheduling",
                "eventTime": "2026-12-20T10:00:00.000000Z",
                "series": {"count": 7, "lastObservedTime": "2026-12-20T10:05:00.000000Z"},
                "involvedObject": {"kind": "Pod", "namespace": "demo", "name": "web"},
            }
        )
        self.assertEqual((e.time, e.count), ("2026-12-20T10:05:00.000000Z", 7))


if __name__ == "__main__":
    unittest.main()
