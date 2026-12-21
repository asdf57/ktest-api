"""t.wait.until: the value, the timeout and the "still waiting" lines."""

import subprocess
import unittest
from unittest import mock

from _fake import Fake, SDKTestCase, fake_platform

from ktest_api import InvalidValue, Node, Unreachable, WaitTimeout
from ktest_api._inventory import Node as SiteNode
from ktest_api._inventory import list_inventory
from ktest_api.osb import Osb, OsbEntry


class UntilTest(SDKTestCase):
    def test_a_node_name_of_a_wrong_form_fails_at_once(self) -> None:
        with self.assertRaises(InvalidValue):
            self.t.wait.node_ready("a/b", timeout=60)

    def test_a_duration_of_a_wrong_form_is_an_invalid_value(self) -> None:
        with self.assertRaises(InvalidValue):
            self.t.wait.until(lambda: False, timeout="5x", interval=0.01)

    def test_returns_the_first_true_value(self) -> None:
        answers = iter([None, False, "done"])
        self.assertEqual(self.t.wait.until(lambda: next(answers), interval=0.01), "done")

    def test_timeout_raises_or_returns_none(self) -> None:
        with self.assertRaises(WaitTimeout):
            self.t.wait.until(lambda: False, timeout=0.05, interval=0.01)
        self.assertIsNone(self.t.wait.until(lambda: False, timeout=0.05, interval=0.01, check=False))

    def test_report_every_sets_the_time_between_the_still_waiting_lines(self) -> None:
        with self.assertLogs("ktest_api", "INFO") as logs:
            self.t.wait.until(
                lambda: False,
                timeout=0.3,
                interval=0.02,
                what="the pod runs",
                check=False,
                status=lambda: "pin-a Pending",
                report_every=0.05,
            )
        lines = [r.getMessage() for r in logs.records]
        self.assertGreaterEqual(len(lines), 3, lines)
        self.assertTrue(all(line.startswith("still waiting: the pod runs (") for line in lines), lines)
        self.assertTrue(all(line.endswith("): pin-a Pending") for line in lines), lines)

    def test_the_default_writes_no_line_in_a_short_wait(self) -> None:
        with self.assertNoLogs("ktest_api", "INFO"):
            self.t.wait.until(lambda: False, timeout=0.1, interval=0.02, check=False)


class LastStateTest(SDKTestCase):
    def test_until_gives_the_last_state_in_wait_timeout(self) -> None:
        with self.assertRaises(WaitTimeout) as caught:
            self.t.wait.until(lambda: [], timeout=0.05, interval=0.01, status=lambda: "2 of 3 run")
        self.assertEqual(caught.exception.result.state, "2 of 3 run")
        with self.assertRaises(WaitTimeout) as caught:
            self.t.wait.until(lambda: {}, timeout=0.05, interval=0.01)
        self.assertEqual(caught.exception.result.state, {})  # the last value of fn()

    def test_new_boot_gives_the_last_state_of_the_node(self) -> None:
        self.answer("k8s_get", {"kind": "Node", "metadata": {"name": "w1"}, "status": {"nodeInfo": {"bootID": "b1"}}})
        with self.assertRaises(WaitTimeout) as caught:
            self.t.wait.new_boot("w1", "b1", timeout=0.05, interval=0.01)
        self.assertEqual(caught.exception.result.state, {"ready": False, "boot_id": "b1", "unschedulable": False})

    def test_new_boot_gives_the_last_api_error(self) -> None:
        self.answer("k8s_get", lambda **_: throw(Unreachable("connection refused")))
        with self.assertRaises(WaitTimeout) as caught:
            self.t.wait.new_boot("w1", "b1", timeout=0.05, interval=0.01)
        self.assertIn("connection refused", str(caught.exception.result.state))


def throw(e: Exception) -> None:
    raise e


class CommandTimeoutStateTest(unittest.TestCase):
    def test_a_local_command_gives_the_end_of_its_output(self) -> None:
        expired = subprocess.TimeoutExpired(["x"], 300, output=b"partial out", stderr=b"partial err")
        with mock.patch("subprocess.run", side_effect=expired), self.assertRaises(WaitTimeout) as caught:
            list_inventory("/nonexistent/hosts.yaml", "ansible-inventory", "/tmp")
        self.assertEqual(caught.exception.result.state, {"stdout": "partial out", "stderr": "partial err"})

    def test_the_cold_boot_script_gives_the_end_of_its_output(self) -> None:
        node = fake_platform_node()
        osb = Osb("http://127.0.0.1:1")
        expired = subprocess.TimeoutExpired(["x"], 1, output="booting", stderr=None)
        with (
            mock.patch.object(Osb, "entry", return_value=OsbEntry(lom="10.0.40.12")),
            mock.patch("subprocess.run", side_effect=expired),
            self.assertRaises(WaitTimeout) as caught,
        ):
            osb.cold_boot(node, timeout=1)
        self.assertEqual(caught.exception.result.state, {"stdout": "booting", "stderr": ""})


def fake_platform_node() -> Node:
    """The node w1 of a Platform with the fake clients."""
    fake = Fake()
    fake.answers["node_list"] = lambda **_: [SiteNode("w1", "10.0.0.1", in_cluster=True)]
    node = fake_platform(fake).node("w1")
    assert node is not None
    return node
