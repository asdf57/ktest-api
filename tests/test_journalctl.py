"""The journalctl command that node.journal.entries() runs: the filters go to the node, not to Python."""

import dataclasses
import datetime
import unittest
from typing import Any, override

from _fake import SDKTestCase

from ktest_api import Result
from ktest_api._inventory import Node as SiteNode
from ktest_api.journal import CLOCK_MARGIN, _journal_errors, journalctl_args


class JournalctlTest(unittest.TestCase):
    def test_filters_become_journalctl_args(self) -> None:
        cmd = journalctl_args(
            boot=-1,
            units=["kubelet.service"],
            identifiers=["kernel"],
            priority="0..3",
            grep="E\\d{4}",
            fields={"_PID": "42"},
            since="-5m",
            until="2026-12-08 10:00:00",
        )
        for arg in (
            "-b",
            "-1",
            "-u",
            "kubelet.service",
            "-t",
            "kernel",
            "-p",
            "0..3",
            "-g",
            "E\\d{4}",
            "--case-sensitive=true",
            "_PID=42",
            "--since=-5m",
            "--until=2026-12-08 10:00:00",
        ):
            self.assertIn(arg, cmd)

    def test_limit_becomes_n(self) -> None:
        cmd = journalctl_args(limit=50)
        self.assertEqual(cmd[cmd.index("-n") :], ["-n", "50"])
        self.assertNotIn("-n", journalctl_args())

    def test_seconds_since_boot_become_a_wider_wall_clock_window(self) -> None:
        cmd = journalctl_args(since=10.0, until=20.0, boot_wall=1000.0)
        self.assertIn(f"--since=@{int(1010 - CLOCK_MARGIN)}", cmd)
        self.assertIn(f"--until=@{int(1020 + CLOCK_MARGIN)}", cmd)

    def test_a_datetime_becomes_unix_seconds(self) -> None:
        start = datetime.datetime(2026, 12, 8, 10, 0, 0, 500000, tzinfo=datetime.UTC)
        cmd = journalctl_args(since=start, until=start)
        self.assertIn(f"--since=@{int(start.timestamp())}", cmd)  # floor
        self.assertIn(f"--until=@{int(start.timestamp()) + 1}", cmd)  # ceil

    def test_all_boots(self) -> None:
        self.assertNotIn("-b", journalctl_args(boot=None))
        self.assertIn("-b", journalctl_args(boot=0))

    def test_only_real_journalctl_errors_count(self) -> None:
        notes = "Specifying boot ID or boot offset has no effect, no persistent journal was found.\n-- No entries --\n"
        self.assertEqual(_journal_errors(notes), [])
        self.assertEqual(_journal_errors(notes + "Failed to parse timestamp: x\n"), ["Failed to parse timestamp: x"])


def _no_pcre(cmd: list[str], **_: Any) -> Result:
    """journalctl without pattern support: -g fails, a command without -g gives no entries."""
    if "-g" in cmd:
        return Result(1, "", "Compiled without pattern matching support", 0.0)
    return Result(0, "", "", 0.0)


class JournalLimitsTest(SDKTestCase):
    @override
    def setUp(self) -> None:
        super().setUp()
        self.answer("node_list", [SiteNode("w1", "10.0.0.1", in_cluster=True)])

    def commands(self) -> list[list[str]]:
        return [params["cmd"] for m, params in self.calls if m == "exec"]

    def test_max_entries_is_the_limit_of_n(self) -> None:
        node = self.node_named("w1")
        node.limits = dataclasses.replace(node.limits, max_entries=10)
        node.journal.entries()
        node.journal.entries(limit=5)
        node.journal.entries(limit=50)
        node.journal.kernel_problems()
        self.assertEqual([c[c.index("-n") + 1] for c in self.commands()], ["11", "6", "11", "11"])

    def test_one_entry_more_tells_truncated(self) -> None:
        lines = "".join(f'{{"MESSAGE": "m{i}", "__MONOTONIC_TIMESTAMP": "{i}"}}\n' for i in range(4))
        self.answer("exec", Result(0, lines, "", 0.0))
        node = self.node_named("w1")
        cut = node.journal.entries(limit=3)
        self.assertEqual(([e.message for e in cut.entries], cut.matched, cut.truncated), (["m1", "m2", "m3"], 3, True))
        whole = node.journal.entries(limit=4)
        self.assertEqual((len(whole.entries), whole.truncated), (4, False))
        self.assertFalse(node.journal.entries().truncated)

    def test_keep_tells_truncated(self) -> None:
        lines = "".join(f'{{"MESSAGE": "m{i}", "__MONOTONIC_TIMESTAMP": "{i}"}}\n' for i in range(4))
        self.answer("exec", Result(0, lines, "", 0.0))
        kept = self.node_named("w1").journal.entries(keep=2)
        self.assertEqual((kept.matched, len(kept.entries), kept.truncated), (4, 2, True))

    def test_keep_limits_the_entries_but_not_the_counts(self) -> None:
        lines = "".join(f'{{"MESSAGE": "port {i} up", "__MONOTONIC_TIMESTAMP": "{i}"}}\n' for i in range(5))
        self.answer("exec", Result(0, lines, "", 0.0))
        node = self.node_named("w1")
        kept = node.journal.entries(group=r"port \d+ (up)", keep=2)
        self.assertEqual((kept.matched, kept.groups, len(kept.entries)), (5, {"up": 5}, 2))
        self.assertEqual(len(node.journal.entries().entries), 5)
        self.assertNotIn("-n", self.commands()[0])

    def test_without_pattern_support_the_command_has_no_grep_option(self) -> None:
        # A unit name can be the same text as the pattern: only the -g option goes away.
        self.answer("exec", lambda cmd, **_: _no_pcre(cmd))
        self.node_named("w1").journal.entries(units=["x.service"], grep="x.service")
        first, second = self.commands()
        self.assertEqual(first[first.index("-u") + 1], "x.service")
        at = first.index("-g")
        self.assertEqual(first[at - 1 : at + 2], ["--case-sensitive=true", "-g", "x.service"])
        self.assertEqual(second, first[: at - 1] + first[at + 2 :])


if __name__ == "__main__":
    unittest.main()
