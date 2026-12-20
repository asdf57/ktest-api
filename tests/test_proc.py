"""Deadlines and child processes (_proc.py)."""

import time
import unittest

from ktest_api._proc import Deadline, run_command


class DeadlineTest(unittest.TestCase):
    def test_no_limit(self) -> None:
        self.assertIsNone(Deadline().remaining())
        self.assertFalse(Deadline().expired())

    def test_a_limit(self) -> None:
        d = Deadline(0.05)
        self.assertGreater(d.remaining() or 0, 0)
        d.sleep(10)  # stops at the deadline
        self.assertTrue(d.expired())


class RunCommandTest(unittest.TestCase):
    def test_the_deadline_stops_the_children_of_the_command(self) -> None:
        # The child "sleep" holds stdout open. Without a kill of the group, the readers wait for it.
        started = time.monotonic()
        done = run_command(Deadline(0.3), ["sh", "-c", "sleep 600 & sleep 600"])
        self.assertLess(time.monotonic() - started, 5)
        self.assertTrue(done.killed)


if __name__ == "__main__":
    unittest.main()
