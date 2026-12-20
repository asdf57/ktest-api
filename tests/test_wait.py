"""t.wait.until: the value, the timeout and the "still waiting" lines."""

import unittest

from _fake import SDKTestCase

from ktest_api import InvalidValue, WaitTimeout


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
        self.assertIsNone(self.t.wait.until(lambda: False, timeout=0.05, interval=0.01, on_timeout="return"))

    def test_report_every_sets_the_time_between_the_still_waiting_lines(self) -> None:
        with self.assertLogs("ktest_api", "INFO") as logs:
            self.t.wait.until(
                lambda: False,
                timeout=0.3,
                interval=0.02,
                what="the pod runs",
                on_timeout="return",
                status=lambda: "pin-a Pending",
                report_every=0.05,
            )
        lines = [r.getMessage() for r in logs.records]
        self.assertGreaterEqual(len(lines), 3, lines)
        self.assertTrue(all(line.startswith("still waiting: the pod runs (") for line in lines), lines)
        self.assertTrue(all(line.endswith("): pin-a Pending") for line in lines), lines)

    def test_the_default_writes_no_line_in_a_short_wait(self) -> None:
        with self.assertNoLogs("ktest_api", "INFO"):
            self.t.wait.until(lambda: False, timeout=0.1, interval=0.02, on_timeout="return")


if __name__ == "__main__":
    unittest.main()
