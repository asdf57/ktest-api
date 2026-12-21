"""k8s.pod() and wait.pods_ready() against the fake API."""

import unittest
from typing import Any
from unittest import mock

from _fake import SDKTestCase

from ktest_api import InvalidValue, Unreachable, WaitTimeout


def pod(name: str, *ready: bool, node: str = "w1") -> dict[str, Any]:
    """A running pod with one container for each item of `ready`."""
    names = [f"c{i}" for i in range(len(ready))]
    return {
        "metadata": {"name": name, "namespace": "n", "labels": {"app": "web"}},
        "spec": {"nodeName": node, "containers": [{"name": c, "image": "app:1"} for c in names]},
        "status": {
            "phase": "Running",
            "containerStatuses": [
                {"name": c, "ready": r, "restartCount": 0, "state": {"running": {}}}
                for c, r in zip(names, ready, strict=True)
            ],
        },
    }


class PodTest(SDKTestCase):
    def test_a_pod_that_exists(self) -> None:
        self.answer("k8s_get", pod("web-1", True))
        found = self.t.k8s.pod("n", "web-1")
        assert found is not None
        self.assertEqual((found.namespace, found.name, found.node, found.ready), ("n", "web-1", "w1", True))
        self.assertIsNone(found.raw)
        self.assertEqual(
            k8s_calls(self.calls),
            [("k8s_get", {"api_version": "v1", "kind": "Pod", "name": "web-1", "namespace": "n"})],
        )

    def test_raw_holds_the_api_object(self) -> None:
        obj = pod("web-1", True)
        self.answer("k8s_get", obj)
        found = self.t.k8s.pod("n", "web-1", raw=True)
        assert found is not None
        self.assertEqual(found.raw, obj)

    def test_a_pod_that_does_not_exist_is_none(self) -> None:
        self.assertIsNone(self.t.k8s.pod("n", "nosuch"))

    def test_a_name_of_a_wrong_form_sends_nothing(self) -> None:
        with self.assertRaises(InvalidValue):
            self.t.k8s.pod("n", "a/b")
        self.assertEqual(k8s_calls(self.calls), [])


class PodsReadyTest(SDKTestCase):
    def test_each_pod_is_ready(self) -> None:
        self.answer("k8s_list", [pod("a", True), pod("b", True, True)])
        result = self.t.wait.pods_ready("n", label_selector="app=web", min_count=2, interval=0.01)
        self.assertTrue(result.ok)
        self.assertEqual(result.state["ready"], 2)
        self.assertEqual(result.state["not_ready"], [])
        params = k8s_calls(self.calls)[0][1]
        self.assertEqual((params["namespace"], params["label_selector"]), ("n", "app=web"))

    def test_the_node_goes_into_the_field_selector(self) -> None:
        self.answer("k8s_list", [pod("a", True)])
        self.t.wait.pods_ready(node="w1", interval=0.01)
        self.assertEqual(k8s_calls(self.calls)[0][1]["field_selector"], "spec.nodeName=w1")

    def test_a_pod_with_one_container_not_ready(self) -> None:
        self.answer("k8s_list", [pod("a", True, False)])
        result = self.t.wait.pods_ready("n", timeout=0.05, interval=0.01, check=False)
        self.assertFalse(result.ok)
        self.assertEqual(
            result.state["not_ready"], [{"namespace": "n", "name": "a", "state": "Running", "not_ready": ["c1"]}]
        )
        self.assertEqual(result.state["summary"], "0 of 1 ready (min_count 0) Running=1")
        with self.assertRaises(WaitTimeout):
            self.t.wait.pods_ready("n", timeout=0.05, interval=0.01)

    def test_a_pod_that_becomes_ready_later(self) -> None:
        answers = iter([[pod("a", True), pod("b", False)], [pod("a", True), pod("b", False)]])
        self.answer("k8s_list", lambda **_: next(answers, [pod("a", True), pod("b", True)]))
        result = self.t.wait.pods_ready("n", min_count=2, timeout=5, interval=0.01)
        self.assertTrue(result.ok)
        self.assertEqual(len(k8s_calls(self.calls)), 3)
        self.assertEqual(result.state["counts"], {"Running": 2})

    def test_the_name_regexp_selects_the_pods(self) -> None:
        self.answer("k8s_list", [pod("web-1", True), pod("db-1", False)])
        self.assertTrue(self.t.wait.pods_ready("n", name="^web-", interval=0.01).ok)

    def test_no_match_is_ready_with_min_count_0(self) -> None:
        result = self.t.wait.pods_ready("n", interval=0.01)
        self.assertTrue(result.ok)
        self.assertEqual(result.state["pods"], 0)

    def test_no_match_times_out_with_min_count_1(self) -> None:
        with self.assertRaises(WaitTimeout) as caught:
            self.t.wait.pods_ready("n", min_count=1, timeout=0.05, interval=0.01)
        self.assertEqual(caught.exception.result.state["summary"], "0 of 0 ready (min_count 1)")

    def test_an_api_error_does_not_stop_the_wait(self) -> None:
        answers = iter([Unreachable("api down")])
        self.answer("k8s_list", lambda **_: _raise_or(next(answers, None), [pod("a", True)]))
        self.assertTrue(self.t.wait.pods_ready("n", timeout=5, interval=0.01).ok)
        self.answer("k8s_list", lambda **_: _raise_or(Unreachable("api down"), []))
        result = self.t.wait.pods_ready("n", timeout=0.05, interval=0.01, check=False)
        self.assertFalse(result.ok)
        self.assertEqual(result.state, {"error": "api down"})

    def test_the_progress_line_shows_the_summary(self) -> None:
        self.answer("k8s_list", [pod("a", False)])
        with mock.patch("ktest_api.wait.PROGRESS_EVERY", 0.02), self.assertLogs("ktest_api", "INFO") as logs:
            self.t.wait.pods_ready("n", label_selector="app=web", timeout=0.1, interval=0.01, check=False)
        lines = [r.getMessage() for r in logs.records]
        self.assertTrue(lines)
        self.assertTrue(
            all(line.startswith("still waiting: pods ready (namespace=n, label_selector=app=web) (") for line in lines),
            lines,
        )
        self.assertTrue(all(line.endswith("): 0 of 1 ready (min_count 0) Running=1") for line in lines), lines)

    def test_a_negative_min_count_is_an_invalid_value(self) -> None:
        with self.assertRaises(InvalidValue):
            self.t.wait.pods_ready("n", min_count=-1)
        self.assertEqual(k8s_calls(self.calls), [])


def k8s_calls(calls: list[tuple[str, dict[str, Any]]]) -> list[tuple[str, dict[str, Any]]]:
    """The calls of the Kubernetes client: the fake platform also reads the node list."""
    return [c for c in calls if c[0].startswith("k8s_")]


def _raise_or(error: Exception | None, value: Any) -> Any:
    """Raises the error if it is not None, else returns the value."""
    if error is not None:
        raise error
    return value


if __name__ == "__main__":
    unittest.main()
