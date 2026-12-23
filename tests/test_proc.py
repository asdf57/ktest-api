"""Deadlines and child processes (_proc.py)."""

import pathlib
import tempfile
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

    def test_a_process_outside_the_group_cannot_hold_the_readers(self) -> None:
        # setsid puts "sleep" in its own session: the kill of the group does not stop it, and it holds
        # stdout open, as the SSH master of share_connections does. The readers stop after OUTPUT_GRACE.
        for deadline, killed in ((Deadline(0.3), True), (Deadline(), False)):
            started = time.monotonic()
            cmd = "echo start; setsid sleep 30 & sleep 1" if killed else "echo start; setsid sleep 30 &"
            done = run_command(deadline, ["sh", "-c", cmd])
            self.assertLess(time.monotonic() - started, 6)
            self.assertEqual(done.killed, killed)
            self.assertEqual(done.stdout, b"start\n")

    def test_the_lines_come_to_on_line(self) -> None:
        lines: list[str] = []
        done = run_command(Deadline(10), ["sh", "-c", "echo a; echo b >&2; printf c"], on_line=lines.append)
        self.assertEqual(sorted(lines), ["a", "b", "c"])
        self.assertEqual((done.stdout, done.stderr), (b"a\nc", b"b\n"))

    def test_an_already_expired_deadline_starts_no_process(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            marker = pathlib.Path(d) / "ran"
            done = run_command(Deadline(0), ["sh", "-c", f"touch {marker}"])
            self.assertTrue(done.killed)
            self.assertEqual(done.duration, 0.0)
            self.assertFalse(marker.exists())


if __name__ == "__main__":
    unittest.main()
