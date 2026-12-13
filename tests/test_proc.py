"""Cancellation contexts (engine/proc.py)."""

import threading
import time
import unittest

from ktest_api.engine.proc import Canceled, Context, run_command


class ContextTest(unittest.TestCase):

    def test_a_child_of_a_cancelled_context_is_cancelled(self) -> None:
        parent = Context()
        parent.cancel()
        made: list[Context] = []
        thread = threading.Thread(target=lambda: made.append(parent.with_timeout(60)), daemon=True)
        thread.start()
        thread.join(5)
        self.assertFalse(thread.is_alive(), "the child of a cancelled context must not hang")
        self.assertIsInstance(made[0].err(), Canceled)

    def test_cancel_reaches_the_children(self) -> None:
        parent = Context()
        child = parent.child()
        parent.cancel()
        self.assertIsInstance(child.err(), Canceled)


class RunCommandTest(unittest.TestCase):

    def test_a_cancel_stops_the_children_of_the_command(self) -> None:
        # The child "sleep" holds stdout open. Without a kill of the group, the readers wait for it.
        ctx = Context()
        threading.Timer(0.3, ctx.cancel).start()
        started = time.monotonic()
        done = run_command(ctx, ["sh", "-c", "sleep 600 & sleep 600"])
        self.assertLess(time.monotonic() - started, 5)
        self.assertTrue(done.killed)


if __name__ == "__main__":
    unittest.main()
