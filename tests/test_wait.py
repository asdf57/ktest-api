"""t.wait.until: the value, the timeout and the "still waiting" lines."""

import os
import pathlib
import tempfile
import time
import unittest
from typing import Any
from unittest import mock

from _fake import Fake, SDKTestCase, fake_platform

from ktest_api import InvalidValue, Node, Unreachable, WaitTimeout
from ktest_api._inventory import Node as SiteNode
from ktest_api._inventory import list_inventory
from ktest_api._proc import Completed, Deadline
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

    def test_short_timeout_does_not_sleep_for_the_full_interval(self) -> None:
        self.answer("k8s_list", [{"metadata": {"name": "a", "namespace": "n"}, "status": {"phase": "Pending"}}])
        for name, call in (
            ("node_ready", lambda: self.t.wait.node_ready("w1", timeout=0.05, check=False)),
            ("pods_settled", lambda: self.t.wait.pods_settled("w1", timeout=0.05, interval=10, check=False)),
            ("pods_ready", lambda: self.t.wait.pods_ready("n", timeout=0.05, interval=10, check=False)),
            ("until", lambda: self.t.wait.until(lambda: False, timeout=0.05, interval=10, check=False)),
        ):
            start = time.monotonic()
            call()
            self.assertLess(time.monotonic() - start, 0.5, name)

    def test_waits_cap_kubernetes_request_deadlines(self) -> None:
        self.answer("k8s_list", [{"metadata": {"name": "a", "namespace": "n"}, "status": {"phase": "Pending"}}])
        self.answer("k8s_get", {"kind": "Node", "metadata": {"name": "w1"}, "status": {"nodeInfo": {"bootID": "b1"}}})
        seen: list[float | None] = []
        real_get = self.t.k8s._api.get  # noqa: SLF001  # inspect the deadline passed to the API client
        real_list = self.t.k8s._api.list  # noqa: SLF001

        def rec_get(deadline: Deadline, *args: Any, **kwargs: Any) -> Any:
            seen.append(deadline.remaining())
            return real_get(deadline, *args, **kwargs)

        def rec_list(deadline: Deadline, *args: Any, **kwargs: Any) -> Any:
            seen.append(deadline.remaining())
            return real_list(deadline, *args, **kwargs)

        with (
            mock.patch.object(self.t.k8s._api, "get", side_effect=rec_get),  # noqa: SLF001
            mock.patch.object(self.t.k8s._api, "list", side_effect=rec_list),  # noqa: SLF001
        ):
            for name, call in (
                ("node_ready", lambda: self.t.wait.node_ready("w1", timeout=0.1, check=False)),
                ("pods_settled", lambda: self.t.wait.pods_settled("w1", timeout=0.1, interval=0.05, check=False)),
                ("pods_ready", lambda: self.t.wait.pods_ready("n", timeout=0.1, interval=0.05, check=False)),
                (
                    "new_boot",
                    lambda: self._expect_timeout(lambda: self.t.wait.new_boot("w1", "b1", timeout=0.1, interval=0.05)),
                ),
            ):
                seen.clear()
                call()
                self.assertTrue(seen, name)
                self.assertTrue(all(r is not None and r <= 0.1 for r in seen), f"{name}: {seen}")

    def test_wait_with_zero_timeout_polls_once(self) -> None:
        self.answer(
            "k8s_get",
            {
                "kind": "Node",
                "metadata": {"name": "w1"},
                "status": {"conditions": [{"type": "Ready", "status": "True"}]},
            },
        )
        self.assertTrue(self.t.wait.node_ready("w1", timeout=0, check=False).ok)
        self.answer("k8s_get", {"kind": "Node", "metadata": {"name": "w1"}})
        res = self.t.wait.node_ready("w1", timeout=0, check=False)
        self.assertFalse(res.ok)
        self.assertEqual(res.state, {"ready": False, "boot_id": "", "unschedulable": False})

    def _expect_timeout(self, fn: Any) -> None:
        with self.assertRaises(WaitTimeout):
            fn()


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
        killed = Completed(-1, b"partial out", b"partial err", 1.5, True)
        with (
            mock.patch("ktest_api._inventory.run_command", return_value=killed),
            self.assertRaises(WaitTimeout) as caught,
        ):
            list_inventory("/nonexistent/hosts.yaml", "ansible-inventory", "/tmp")
        self.assertEqual(caught.exception.result.elapsed, 1.5)
        self.assertEqual(caught.exception.result.state, {"stdout": "partial out", "stderr": "partial err"})

    def test_the_cold_boot_script_gives_the_end_of_its_output(self) -> None:
        node = fake_platform_node()
        osb = Osb("http://127.0.0.1:1")
        killed = Completed(-1, b"booting", b"", 0.75, True)
        with (
            mock.patch.object(Osb, "entry", return_value=OsbEntry(lom="10.0.40.12")),
            mock.patch("ktest_api.osb.run_command", return_value=killed),
            self.assertRaises(WaitTimeout) as caught,
        ):
            osb.cold_boot(node, timeout=1)
        self.assertEqual(caught.exception.result.elapsed, 0.75)
        self.assertEqual(caught.exception.result.state, {"stdout": "booting", "stderr": ""})

    def test_cold_boot_with_expired_timeout_sends_no_request(self) -> None:
        node = fake_platform_node()
        osb = Osb("http://127.0.0.1:1")
        with mock.patch.object(Osb, "entry") as entry, self.assertRaises(WaitTimeout) as caught:
            osb.cold_boot(node, timeout=0)
        entry.assert_not_called()
        self.assertEqual(caught.exception.result.elapsed, 0.0)
        self.assertIn("not sent", str(caught.exception.result.state))

    def test_cold_boot_shares_timeout_with_entry_and_kills_child_process_group(self) -> None:
        node = fake_platform_node()
        with tempfile.TemporaryDirectory() as d:
            pid_file = pathlib.Path(d) / "child.pid"
            script = pathlib.Path(d) / "slow_boot.sh"
            script.write_text(f"#!/bin/sh\nsleep 600 &\necho $! > {pid_file}\nsleep 600\n")
            script.chmod(0o755)
            osb = Osb("http://127.0.0.1:1", cold_boot_script=str(script))
            seen_timeouts: list[float] = []

            def fake_entry(_node: Node, timeout: float = 30) -> OsbEntry:
                seen_timeouts.append(timeout)
                return OsbEntry(lom="10.0.40.12")

            started = time.monotonic()
            with mock.patch.object(Osb, "entry", side_effect=fake_entry), self.assertRaises(WaitTimeout):
                osb.cold_boot(node, timeout=0.3)
            self.assertLess(time.monotonic() - started, 5)
            self.assertEqual(len(seen_timeouts), 1)
            self.assertLessEqual(seen_timeouts[0], 0.3)
            self.assertTrue(pid_file.exists())
            self.assertTrue(_is_gone(int(pid_file.read_text().strip())))

    def test_list_inventory_kills_child_process_group_on_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            pid_file = pathlib.Path(d) / "child.pid"
            script = pathlib.Path(d) / "slow_inv.sh"
            script.write_text(f"#!/bin/sh\nsleep 600 &\necho $! > {pid_file}\nsleep 600\n")
            script.chmod(0o755)
            started = time.monotonic()
            with (
                mock.patch("ktest_api._inventory.Deadline", return_value=Deadline(0.3)),
                self.assertRaises(WaitTimeout),
            ):
                list_inventory("/nonexistent/hosts.yaml", str(script), d)
            self.assertLess(time.monotonic() - started, 5)
            self.assertTrue(pid_file.exists())
            self.assertTrue(_is_gone(int(pid_file.read_text().strip())))


def _is_gone(pid: int) -> bool:
    """Returns True once pid does not exist or is a zombie waiting for init to reap it."""
    end = time.monotonic() + 1.0
    while time.monotonic() < end:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        try:
            stat = pathlib.Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        except OSError:
            return True
        if stat.rsplit(")", 1)[-1].split()[0] == "Z":
            return True
        time.sleep(0.01)
    return False


def fake_platform_node() -> Node:
    """The node w1 of a Platform with the fake clients."""
    fake = Fake()
    fake.answers["node_list"] = lambda **_: [SiteNode("w1", "10.0.0.1", in_cluster=True)]
    node = fake_platform(fake).node("w1")
    assert node is not None
    return node
