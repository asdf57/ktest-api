"""t.wait.until: the value, the timeout and the "still waiting" lines."""

import unittest
from unittest import mock

from _fake import SDKTestCase

from ktest_api import WaitTimeout


class UntilTest(SDKTestCase):
    def test_returns_the_first_true_value(self) -> None:
        answers = iter([None, False, "done"])
        self.assertEqual(self.t.wait.until(lambda: next(answers), interval=0.01), "done")

    def test_timeout_raises_or_returns_none(self) -> None:
        with self.assertRaises(WaitTimeout):
            self.t.wait.until(lambda: False, timeout=0.05, interval=0.01)
        self.assertIsNone(self.t.wait.until(lambda: False, timeout=0.05, interval=0.01, on_timeout="return"))

    def test_report_every_sets_the_time_between_the_still_waiting_lines(self) -> None:
        with mock.patch.object(self.t, "log") as log:
            self.t.wait.until(
                lambda: False,
                timeout=0.3,
                interval=0.02,
                what="the pod runs",
                on_timeout="return",
                status=lambda: "pin-a Pending",
                report_every=0.05,
            )
        lines = [str(c.args[0]) for c in log.call_args_list]
        self.assertGreaterEqual(len(lines), 3, lines)
        self.assertTrue(all(line.startswith("still waiting: the pod runs (") for line in lines), lines)
        self.assertTrue(all(line.endswith("): pin-a Pending") for line in lines), lines)

    def test_the_default_writes_no_line_in_a_short_wait(self) -> None:
        with mock.patch.object(self.t, "log") as log:
            self.t.wait.until(lambda: False, timeout=0.1, interval=0.02, on_timeout="return")
        log.assert_not_called()


if __name__ == "__main__":
    unittest.main()
